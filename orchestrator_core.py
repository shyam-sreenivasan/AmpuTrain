"""AmpuTrain: serial hardware interface and Python-owned experiment recording.

Arduino knows hardware only. Sessions and episodes exist exclusively in Python.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import select
import termios
import threading
import time
import tty
from collections import deque
from pathlib import Path

from protocol import parse


class SerialDevice:
    """One serial reader handles ACKs and telemetry; callbacks cannot kill it."""
    SPEEDS = {9600: termios.B9600, 115200: termios.B115200, 230400: termios.B230400}

    def __init__(self, port, callback, baud=115200):
        self.port, self.callback = port, callback
        self.fd = None
        self.running = False
        self.reader = None
        self.pending = {}
        self.request_id = 0
        self.command_lock = threading.Lock()  # exactly one in-flight command
        self.lock = threading.Lock()  # short-lived pending registry lock
        self.rx = bytearray()
        self.issues = []
        self.boot_id = None
        self.boot_seen = False
        try:
            self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            tty.setraw(self.fd)
            attrs = termios.tcgetattr(self.fd)
            attrs[4] = attrs[5] = self.SPEEDS[baud]
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            self.running = True
            self.reader = threading.Thread(target=self._read, daemon=True)
            self.reader.start()
            # Opening a physical Uno USB port resets the bootloader. Not used for PTYs.
            if os.path.realpath(port).startswith(('/dev/ttyACM', '/dev/ttyUSB')):
                time.sleep(2.5)
        except Exception:
            self.close()
            raise

    def issue(self, issue):
        self.issues.append(str(issue))
        del self.issues[:-30]

    def _read(self):
        try:
            while self.running:
                readable, _, _ = select.select([self.fd], [], [], .05)
                if not readable:
                    continue
                data = os.read(self.fd, 8192)
                if not data:
                    raise OSError('serial EOF')
                self.rx.extend(data)
                if len(self.rx) > 8192 and b'\n' not in self.rx:
                    self.rx.clear()
                    self.issue('Serial frame too long')
                while b'\n' in self.rx:
                    frame, _, remaining = self.rx.partition(b'\n')
                    self.rx = bytearray(remaining)
                    try:
                        event = parse(frame.decode('ascii', 'replace'))
                    except (ValueError, UnicodeError) as exc:
                        self.issue('Invalid serial frame: ' + str(exc))
                        continue
                    if event['type'] == 'ack':
                        with self.lock:
                            slot = self.pending.get(event['id'])
                            if slot:
                                slot['response'] = event
                                slot['ready'].set()
                    elif event['type'] == 'boot':
                        if self.boot_seen:
                            self.issue('Arduino reboot detected')
                            with self.lock:
                                for slot in self.pending.values():
                                    slot['error'] = 'DEVICE_RESET'
                                    slot['ready'].set()
                        self.boot_id = event['boot_id']
                        self.boot_seen = True
                        try:
                            self.callback(event)
                        except Exception as exc:
                            self.issue('Event processing: ' + repr(exc))
                    else:
                        try:
                            self.callback(event)
                        except Exception as exc:
                            self.issue('Event processing: ' + repr(exc))
        except (OSError, ValueError) as exc:
            if self.running:
                self.issue('Serial disconnected: ' + str(exc))
        finally:
            self.running = False
            with self.lock:
                for slot in self.pending.values():
                    slot['error'] = 'DISCONNECTED'
                    slot['ready'].set()

    def command(self, op, *args, timeout=2.0):
        # One command at a time, without holding the telemetry/pending lock across ACK wait.
        with self.command_lock:
            if not self.running:
                raise RuntimeError('DISCONNECTED')
            self.request_id += 1
            req_id = self.request_id
            slot = {'ready': threading.Event(), 'response': None, 'error': None}
            with self.lock:
                self.pending[req_id] = slot
            frame = (','.join(map(str, ('CMD', req_id, op, *args))) + '\n').encode('ascii')
            try:
                deadline = time.monotonic() + timeout
                pos = 0
                while pos < len(frame):
                    try:
                        count = os.write(self.fd, frame[pos:])
                        pos += count
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError('Serial transmit stalled')
                        time.sleep(.005)
                slot['ready'].wait(timeout)
            finally:
                with self.lock:
                    self.pending.pop(req_id, None)
            if slot['error']:
                raise RuntimeError(slot['error'])
            response = slot['response']
            if response is None:
                raise TimeoutError(f'Command {req_id} ({op}) timed out; outcome unknown')
            if not response['ok']:
                raise RuntimeError(response['fields'][0] if response['fields'] else 'ERROR')
            return response['fields']

    def close(self):
        self.running = False
        if self.reader is not None and threading.current_thread() is not self.reader:
            self.reader.join(timeout=1)
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


class Orchestrator:
    SCHEMAS = {
        'emg': ['t_us', 'seq', 'device', 'value'],
        'emg_state': ['t_us', 'e1_active', 'e1_amp', 'e2_active', 'e2_amp'],
        'calibration_events': ['t_us', 'device', 'min', 'max', 'threshold'],
        'motor_events': ['t_us', 'device', 'event', 'pwm'],
        'markers': ['t_us', 'event'],
        'events': ['t_us', 'type', 'device', 'event', 'details'],
    }

    def __init__(self, port, data_dir='data'):
        self.lock = threading.RLock()
        self.root = Path(data_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.session = None
        self.folder = None
        self.streaming = False
        self.record_open = False
        self.marker_finished = False
        self.files, self.writers = {}, {}
        self.latest_us, self.last_receive_monotonic = 0, None
        self.count = 0
        self.last_seq = {}
        self.emg = deque(maxlen=4000)
        self.emg_states = deque(maxlen=500)
        self.motor = deque(maxlen=1000)
        self.markers = deque(maxlen=100)
        self.state_listener = None
        self.epoch_wraps = 0
        self.last_device_us = None
        self.hardware_reset = False
        # Callback-visible fields MUST be initialized before reader starts.
        self.serial = SerialDevice(port, self._on_event)

    def cmd(self, *args):
        return self.serial.command(*args)

    def status(self):
        return self.cmd('STATUS')

    def discover(self):
        fields = self.cmd('DISCOVER')
        return [tuple(x.split('|')) for x in fields[0].split(';')]

    def _timestamp(self, raw):
        """Unwrap micros() rollover for session files and graph (uint32)."""
        if self.last_device_us is not None and raw < self.last_device_us and self.last_device_us - raw > 0x80000000:
            self.epoch_wraps += 1
        self.last_device_us = raw
        return raw + (self.epoch_wraps << 32)

    def _write(self, name, values):
        self.writers[name].writerow(values)
        self.files[name].flush()

    def _event(self, typ, e):
        self._write('events', {'t_us': e.get('t_us', ''), 'type': typ,
                               'device': e.get('device', ''),
                               'event': e.get('event', e.get('status', '')),
                               'details': json.dumps(e)})

    def _on_event(self, event):
        listener = None
        with self.lock:
            if event['type'] == 'boot':
                # A reboot in mid-stream makes this run incomplete; don't assume clock continuity.
                if self.session and self.streaming:
                    self.hardware_reset = True
                    self.serial.issue('Device rebooted during live session; stop and restart')
                return
            e = dict(event)
            if 't_us' in e:
                e['t_us'] = self._timestamp(e['t_us'])
                self.latest_us = e['t_us']
                self.last_receive_monotonic = time.monotonic()
            if not self.session:
                return
            typ = e['type']
            if typ == 'emg':
                self.emg.append(e)
                self.count += 1
                self._write('emg', {k: e[k] for k in ('t_us', 'seq', 'device', 'value')})
                last = self.last_seq.get(e['device'])
                if last is not None and e['seq'] != (last + 1) & 0xffffffff:
                    self.files['diagnostics'].write(f'GAP {e["device"]} {last}->{e["seq"]}\n')
                    self.files['diagnostics'].flush()
                self.last_seq[e['device']] = e['seq']
            elif typ == 'emg_state':
                self.emg_states.append(e)
                self._write('emg_state', {k: e[k] for k in ('t_us', 'e1_active', 'e1_amp', 'e2_active', 'e2_amp')})
                if self.streaming:
                    listener = self.state_listener
            elif typ == 'calibration':
                self._write('calibration_events', {k: e[k] for k in ('t_us', 'device', 'min', 'max', 'threshold')})
            elif typ == 'motor':
                self.motor.append(e)
                self._write('motor_events', {k: e[k] for k in ('t_us', 'device', 'event', 'pwm')})
                self._event(typ, e)
            elif typ == 'state':
                self._event(typ, e)
        if listener:
            try:
                listener(e)
            except Exception as exc:
                self.serial.issue('Consumer forwarding: ' + repr(exc))

    def _marker_timestamp(self):
        # Estimate device time from latest received device timestamp and PC monotonic time.
        # This is not hardware-synchronized; uncertainty includes USB/serial scheduling latency.
        if self.last_receive_monotonic is None:
            raise RuntimeError('No Arduino timestamps received; cannot mark episode')
        return self.latest_us + max(0, int((time.monotonic() - self.last_receive_monotonic) * 1_000_000))

    def new_session(self):
        with self.lock:
            if self.session:
                raise ValueError('A session is already open')
            sid = dt.datetime.now().strftime('%Y%m%d_%H%M%S_%f')
            folder = self.root / ('session_' + sid)
            folder.mkdir()
            self.files, self.writers = {}, {}
            for name, cols in self.SCHEMAS.items():
                handle = (folder / (name + '.csv')).open('w', newline='', encoding='utf-8')
                self.files[name] = handle
                writer = csv.DictWriter(handle, fieldnames=cols)
                writer.writeheader()
                self.writers[name] = writer
            self.files['diagnostics'] = (folder / 'diagnostics.txt').open('w')
            self.emg.clear(); self.emg_states.clear(); self.motor.clear(); self.markers.clear()
            self.count = 0
            self.last_seq.clear()
            self.streaming = False
            self.record_open = False
            self.marker_finished = False
            self.hardware_reset = False
            self.folder, self.session = folder, sid
            (folder / 'session.json').write_text(json.dumps({
                'session_id': sid, 'started_utc': dt.datetime.now(dt.timezone.utc).isoformat(),
                'port': self.serial.port, 'protocol': 2,
                'clock': 'Arduino uint32 micros, unwrapped by Python',
                'marker_clock': 'Python estimated Arduino time using latest serial sample; approximate',
                'episode_markers_owner': 'Python'
            }, indent=2))
            return folder

    def start_live(self):
        with self.lock:
            if not self.session:
                raise ValueError('Create a session before starting Live')
            if self.streaming:
                raise ValueError('Live is already active')
            if self.hardware_reset:
                raise RuntimeError('Arduino rebooted; end this session and start a fresh one')
        fields = self.status()
        if 'STREAM=ON' in fields:
            raise RuntimeError('Arduino is already streaming; reconnect or stop the stale stream first')
        self.cmd('STREAM', 'START')
        with self.lock:
            self.streaming = True
        return self.folder

    def mark(self, start):
        with self.lock:
            if not self.session or not self.streaming:
                raise ValueError('Start Live before marking an episode')
            if self.hardware_reset:
                raise RuntimeError('Device clock reset; cannot mark episode')
            if self.marker_finished:
                raise ValueError('This session already contains an episode')
            if self.record_open == start:
                raise ValueError('Episode marker out of order')
            e = {'type': 'marker', 't_us': self._marker_timestamp(),
                 'event': 'RECORD_START' if start else 'RECORD_STOP'}
            self.markers.append(e)
            self._write('markers', {'t_us': e['t_us'], 'event': e['event']})
            self._event('marker', e)
            self.record_open = bool(start)
            if not start:
                self.marker_finished = True

    def _finish(self, status):
        with self.lock:
            if not self.session:
                return None
            folder = self.folder
            meta_path = folder / 'session.json'
            meta = json.loads(meta_path.read_text())
            meta.update({'ended_utc': dt.datetime.now(dt.timezone.utc).isoformat(),
                         'samples': self.count, 'state': status,
                         'episode_complete': self.marker_finished and not self.record_open})
            meta_path.write_text(json.dumps(meta, indent=2))
            for f in self.files.values():
                f.close()
            self.files, self.writers = {}, {}
            self.session, self.folder, self.streaming = None, None, False
            self.record_open, self.marker_finished = False, False
            return folder

    def stop_live(self):
        with self.lock:
            if not self.session:
                raise ValueError('No open session')
            active = self.streaming
        error = None
        if active:
            try:
                self.cmd('STREAM', 'STOP')
            except Exception as exc:
                error = exc
        folder = self._finish('INTERRUPTED' if error or self.hardware_reset else 'CLOSED')
        if error:
            raise RuntimeError(f'Session saved as interrupted: {error}')
        return folder

    def snapshot(self):
        with self.lock:
            cutoff = self.latest_us - 5_000_000
            return {'session': self.session, 'streaming': self.streaming,
                    'emg': [{'t_us': e['t_us'], 'e1': e['value'] if e['device'] == 'E1' else None,
                             'e2': e['value'] if e['device'] == 'E2' else None}
                            for e in self.emg if e['t_us'] >= cutoff],
                    'emg_state': list(self.emg_states), 'motor': list(self.motor),
                    'markers': list(self.markers), 'latest_us': self.latest_us, 'count': self.count}

    def close(self):
        if self.session:
            try:
                self.stop_live()
            except Exception:
                self._finish('INTERRUPTED')
        try:
            if self.serial.running:
                self.cmd('DISABLE')
        except Exception:
            pass
        self.serial.close()
