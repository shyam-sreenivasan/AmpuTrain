"""EMG input for AmpuTrain.

Reads the orchestrator's EMG_STATE messages, turns them into game actions, and
sends buzzer cues back.

Incoming (newline-terminated, from the orchestrator):
    EMG_STATE,<E1_ACTIVE>,<E1_AMPLITUDE>,<E2_ACTIVE>,<E2_AMPLITUDE>
    e.g. EMG_STATE,1,80,0,15

Outgoing, written to the same connection when a new obstacle needs a response
(1 = buzz that sensor's buzzer; the field order matches EMG_STATE). CUE_FORMAT
below is a proposal and must be confirmed against the orchestrator:
    CUE,<E1>,<E2>      e.g. CUE,1,0 hop (E1)   CUE,0,1 duck (E2)   CUE,1,1 eat (both)

Mapping: E1 only = hop, E2 only = duck, both = eat, neither = neutral.

Where the game connects (game.py --emg SOURCE):
    /dev/pts/N          Linux pseudo-terminal exposed by the orchestrator (standard library only)
    tcp://host:port     a TCP socket
    COM5, /dev/ttyACM0  a serial port (needs: pip install pyserial)
    --emg-sim           no hardware: hold keys 1 and 2 to act as E1 and E2
"""
import os
import socket
import threading
import time
from collections import namedtuple

COINCIDENCE_WINDOW = 0.12   # seconds to wait for the second muscle before treating a contraction as single
STALE_AFTER = 0.5           # seconds without a message before the player counts as neutral
RECONNECT_EVERY = 1.0       # seconds between reconnect attempts
DEFAULT_BAUD = 115200       # only used for real serial ports; unconfirmed
CUE_FORMAT = "CUE,{e1},{e2}\n"

EmgState = namedtuple("EmgState", "e1_active e1_amp e2_active e2_amp")


def parse_emg_state(line):
    """Parse one EMG_STATE line. Returns an EmgState, or None if it is malformed."""
    if isinstance(line, (bytes, bytearray)):
        line = bytes(line).decode("ascii", "ignore")
    parts = line.strip().split(",")
    if len(parts) != 5 or parts[0] != "EMG_STATE":
        return None
    try:
        a1, m1, a2, m2 = int(parts[1]), float(parts[2]), int(parts[3]), float(parts[4])
    except ValueError:
        return None
    if a1 not in (0, 1) or a2 not in (0, 1):
        return None
    clamp = lambda v: max(0.0, min(100.0, v))
    return EmgState(bool(a1), clamp(m1), bool(a2), clamp(m2))


class ActionDecoder:
    """Turns the two active flags into one action per contraction.

    - A contraction fires once; the player must return to neutral before the next.
    - When one muscle activates, wait COINCIDENCE_WINDOW for the other. If it joins, that is
      "eat"; if not, it is "hop" (E1) or "duck" (E2). A pulse released inside the window still
      counts as the single action.
    """

    def __init__(self, window=COINCIDENCE_WINDOW):
        self.window = window
        self.state = "armed"        # armed, pending, fired
        self.first_at = 0.0
        self.first = None           # "hop" or "duck": which muscle came first

    @staticmethod
    def _single(e1, e2):
        return "hop" if e1 else "duck"

    def update(self, e1, e2, now):
        """Feed the current flags; returns "hop", "duck", "eat" or None."""
        if not e1 and not e2:
            action = None
            if self.state == "pending":
                action = self.first          # released inside the window: single action
            self.state = "armed"
            return action
        if self.state == "fired":
            return None
        if e1 and e2:
            self.state = "fired"
            return "eat"
        if self.state == "armed":
            self.state, self.first_at, self.first = "pending", now, self._single(e1, e2)
            return None
        if now - self.first_at >= self.window:       # pending, window over, still single
            self.state = "fired"
            return self._single(e1, e2)
        return None


# ----------------------------------------------------------------------------
# Transports: each reads bytes (b"" on timeout; raises on a lost connection)
# ----------------------------------------------------------------------------
class SocketTransport:
    def __init__(self, host, port):
        self.host, self.port, self.sock = host, port, None

    def open(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=2)
        self.sock.settimeout(0.1)

    def read(self):
        try:
            data = self.sock.recv(4096)
        except socket.timeout:
            return b""
        if not data:
            raise ConnectionError("connection closed")
        return data

    def write(self, data):
        self.sock.sendall(data)

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            finally:
                self.sock = None


class FileTransport:
    """A Linux pseudo-terminal slave (e.g. /dev/pts/3), opened raw with the standard library only."""

    def __init__(self, path):
        self.path, self.fd = path, None

    def open(self):
        import termios
        import tty
        self.fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            tty.setraw(self.fd)                      # no echo, no line editing
        except termios.error:
            pass

    def read(self):
        import select
        ready, _, _ = select.select([self.fd], [], [], 0.1)
        if not ready:
            return b""
        data = os.read(self.fd, 4096)                # raises OSError when the other end closes
        if not data:
            raise ConnectionError("end of file")
        return data

    def write(self, data):
        os.write(self.fd, data)

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None


class SerialTransport:
    def __init__(self, port, baud):
        self.port, self.baud, self.ser = port, baud, None

    def open(self):
        try:
            import serial
        except ImportError:
            raise SystemExit("Reading a serial port needs pyserial: python -m pip install pyserial")
        self.ser = serial.Serial(self.port, self.baud, timeout=0.1)

    def read(self):
        return self.ser.read(max(1, self.ser.in_waiting))

    def write(self, data):
        self.ser.write(data)

    def close(self):
        if self.ser:
            try:
                self.ser.close()
            finally:
                self.ser = None


def make_transport(spec, baud=DEFAULT_BAUD):
    if spec.startswith("tcp://"):
        host, _, port = spec[len("tcp://"):].rpartition(":")
        return SocketTransport(host or "127.0.0.1", int(port))
    if os.name == "posix" and spec.startswith("/dev/pts/"):
        return FileTransport(spec)
    return SerialTransport(spec, baud)


# ----------------------------------------------------------------------------
# The object the game uses
# ----------------------------------------------------------------------------
class EmgInput:
    simulated = False

    def __init__(self, transport=None, window=COINCIDENCE_WINDOW, stale_after=STALE_AFTER):
        self.transport = transport
        self.decoder = ActionDecoder(window)
        self.stale_after = stale_after
        self.connected = False
        self.cues_sent = []
        self._latest = None          # (EmgState, time received); only the newest is kept
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    # -- background reader ---------------------------------------------------
    def start(self):
        if self.transport is not None and self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
        if self.transport is not None:
            self.transport.close()

    def _run(self):
        buf = b""
        while not self._stop.is_set():
            try:
                if not self.connected:
                    self.transport.open()
                    self.connected, buf = True, b""
                buf += self.transport.read()
                *lines, buf = buf.split(b"\n")
                newest = None
                for line in lines:
                    state = parse_emg_state(line)
                    if state:
                        newest = state
                if newest:
                    with self._lock:
                        self._latest = (newest, time.monotonic())
                if len(buf) > 4096:
                    buf = b""
            except (OSError, ConnectionError):
                self.connected = False
                try:
                    self.transport.close()
                except OSError:
                    pass
                self._stop.wait(RECONNECT_EVERY)

    # -- used by the game ------------------------------------------------------
    def current(self, now=None):
        """(e1_active, e2_active); neutral if no fresh message has arrived."""
        now = time.monotonic() if now is None else now
        with self._lock:
            latest = self._latest
        if latest is None or now - latest[1] > self.stale_after:
            return False, False
        return latest[0].e1_active, latest[0].e2_active

    def poll(self, now=None):
        """Call once per frame; returns a list of actions to perform (usually empty or one)."""
        now = time.monotonic() if now is None else now
        e1, e2 = self.current(now)
        action = self.decoder.update(e1, e2, now)
        return [action] if action else []

    def send_cue(self, e1, e2):
        """Ask the orchestrator to buzz the given sensors' buzzers. Returns True if it was written."""
        message = CUE_FORMAT.format(e1=int(bool(e1)), e2=int(bool(e2)))
        self.cues_sent.append(message.strip())
        if self.transport is None or not self.connected:
            return False
        try:
            self.transport.write(message.encode("ascii"))
            return True
        except (BlockingIOError, socket.timeout):    # the other end isn't reading cues; stay connected
            return False
        except OSError:
            self.connected = False
            return False


class SimulatedEmg(EmgInput):
    """No hardware: the game feeds it the state of keys 1 and 2."""
    simulated = True

    def __init__(self, **kw):
        super().__init__(None, **kw)
        self.connected = True

    def feed(self, e1, e2, now=None):
        now = time.monotonic() if now is None else now
        amp = lambda on: 80.0 if on else 0.0
        with self._lock:
            self._latest = (EmgState(bool(e1), amp(e1), bool(e2), amp(e2)), now)

    def send_cue(self, e1, e2):
        message = CUE_FORMAT.format(e1=int(bool(e1)), e2=int(bool(e2))).strip()
        self.cues_sent.append(message)
        print(message)
        return True
