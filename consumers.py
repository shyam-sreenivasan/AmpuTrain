"""Optional downstream serial destinations; nonblocking, latest-state forwarding."""
import errno, os, pty, queue, select, termios, threading, tty
from collections import deque

class Consumer:
    def __init__(self,name,path,source_path):
        self.name=name;self.path=path;self.source_path=source_path
        self.fd=None;self.error='';self.sent=0;self.dropped=0
        self.lock=threading.RLock();self.pending=queue.Queue(maxsize=1)
        self.thread=None;self.stopping=threading.Event()

    def connect(self):
        with self.lock:
            if self.fd is not None:return
            if os.path.realpath(self.path)==os.path.realpath(self.source_path):raise ValueError('Consumer cannot share the EMG serial port')
            try:
                fd=os.open(self.path,os.O_RDWR|os.O_NOCTTY|os.O_NONBLOCK)
                tty.setraw(fd)
                attrs=termios.tcgetattr(fd)
                attrs[4]=attrs[5]=termios.B115200
                termios.tcsetattr(fd,termios.TCSANOW,attrs)
            except (OSError,ValueError,termios.error) as exc:
                self.error=str(exc)
                raise RuntimeError(f'{self.name} unavailable: {exc}') from exc
            self.fd=fd;self.error='';self.stopping.clear()
            self.thread=threading.Thread(target=self._writer,daemon=True)
            self.thread.start()

    def _writer(self):
        import select
        while not self.stopping.is_set():
            try:msg=self.pending.get(timeout=.1)
            except queue.Empty:continue
            if msg is None:continue
            try:
                if self.fd is None:break
                offset=0
                while offset<len(msg) and not self.stopping.is_set():
                    _,w,_=select.select([],[self.fd],[],.05)
                    if not w:
                        # Never send delayed control states; discard old update.
                        self.dropped+=1;break
                    offset+=os.write(self.fd,msg[offset:])
                if offset==len(msg):self.sent+=1
            except (OSError,ValueError,termios.error) as exc:
                with self.lock:
                    self.error='Serial disconnected: '+str(exc)
                    if self.fd is not None:
                        try:os.close(self.fd)
                        except OSError:pass
                        self.fd=None
                break

    def publish(self,message):
        if self.fd is None:return
        try:self.pending.put_nowait(message)
        except queue.Full:
            try:self.pending.get_nowait()
            except queue.Empty:pass
            self.dropped+=1
            try:self.pending.put_nowait(message)
            except queue.Full:pass

    def disconnect(self):
        with self.lock:
            self.stopping.set()
            if self.thread and self.thread is not threading.current_thread():self.thread.join(timeout=.3)
            if self.fd is not None:
                try:os.close(self.fd)
                except OSError:pass
            self.fd=None;self.thread=None
            while not self.pending.empty():
                try:self.pending.get_nowait()
                except queue.Empty:break

    def info(self):
        return dict(name=self.name,path=self.path,state='CONNECTED' if self.fd is not None else 'DISCONNECTED',error=self.error,sent=self.sent,dropped=self.dropped)

class GamePTYConsumer(Consumer):
    """Own the PTY master and expose its slave for the game to read.

    The game opens `path` (a symlink to /dev/pts/N).  The orchestrator
    writes EMG_STATE to the master and dispatches valid game CUE lines.
    """

    def __init__(self, name, path, source_path, on_cue=None):
        super().__init__(name, path, source_path)
        self.slave_fd = None
        self.reader = None
        self.cues = deque(maxlen=20)
        self.on_cue = on_cue
        self.owned_link_target = None

    def connect(self):
        with self.lock:
            if self.fd is not None:
                return
            if os.path.realpath(self.path) == os.path.realpath(self.source_path):
                raise ValueError('Consumer cannot share the EMG serial port')
            master = slave = None
            try:
                if os.path.lexists(self.path):
                    # Never silently replace somebody else's active PTY.
                    if not os.path.islink(self.path) or os.path.exists(self.path):
                        raise RuntimeError(f'{self.path} already exists; stop the old bridge or remove the conflicting file')
                    os.unlink(self.path)  # dangling symlink left by a crashed bridge
                master, slave = pty.openpty()
                tty.setraw(slave)
                slave_path = os.ttyname(slave)
                os.symlink(slave_path, self.path)
                os.set_blocking(master, False)
                self.fd = master
                self.slave_fd = slave  # Keep master alive even before game opens slave.
                self.owned_link_target = slave_path
                self.error = ''
                self.stopping.clear()
                self.thread = threading.Thread(target=self._writer, daemon=True)
                self.reader = threading.Thread(target=self._read_cues, daemon=True)
                self.thread.start()
                self.reader.start()
            except (OSError, ValueError, RuntimeError) as exc:
                for descriptor in (master, slave):
                    if descriptor is not None:
                        try: os.close(descriptor)
                        except OSError: pass
                if self.owned_link_target and os.path.islink(self.path) and os.readlink(self.path) == self.owned_link_target:
                    os.unlink(self.path)
                self.fd = self.slave_fd = None
                self.owned_link_target = None
                self.error = str(exc)
                raise RuntimeError(f'{self.name} unavailable: {exc}') from exc

    def _read_cues(self):
        pending = b''
        discard_line = False
        while not self.stopping.is_set():
            try:
                fd = self.fd
                if fd is None:
                    return
                ready, _, _ = select.select([fd], [], [], 0.1)
                if not ready:
                    continue
                data = os.read(fd, 1024)
                if not data:
                    continue
                pending += data
                *lines, pending = pending.split(b'\n')
                if discard_line and lines:
                    lines.pop(0)
                    discard_line = False
                if len(pending) > 4096:
                    pending = b''
                    discard_line = True
                for line in lines:
                    if self.stopping.is_set():
                        return
                    line = line.removesuffix(b'\r').decode('ascii', 'replace')
                    if line:
                        self.cues.append(line)
                    fields = line.split(',')
                    if (self.on_cue and len(fields) == 3 and fields[0] == 'CUE'
                            and all(flag in ('0', '1') for flag in fields[1:])):
                        motors = tuple(motor for motor, flag in zip(('M1', 'M2'), fields[1:]) if flag == '1')
                        if motors:
                            self.error = self.on_cue(self, motors)
            except (OSError, ValueError):
                return

    def disconnect(self):
        with self.lock:
            self.stopping.set()
            fd, slave = self.fd, self.slave_fd
            self.fd = self.slave_fd = None
            writer, reader = self.thread, self.reader
            self.thread = self.reader = None
            link = self.owned_link_target
            self.owned_link_target = None
            while not self.pending.empty():
                try: self.pending.get_nowait()
                except queue.Empty: break
        for descriptor in (fd, slave):
            if descriptor is not None:
                try: os.close(descriptor)
                except OSError: pass
        for thread in (writer, reader):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=0.5)
        if link and os.path.islink(self.path) and os.readlink(self.path) == link:
            os.unlink(self.path)

    def info(self):
        result = super().info()
        result['type'] = 'pty'
        result['slave'] = self.owned_link_target
        result['received_cues'] = list(self.cues)
        return result


class ConsumerHub:
    def __init__(self, definitions, source_path, on_game_cue=None):
        self.items = {}
        for definition in definitions:
            name, path = definition['name'], definition['path']
            if name.casefold() == 'game':
                self.items[name] = GamePTYConsumer(name, path, source_path, on_game_cue)
            else:
                self.items[name] = Consumer(name, path, source_path)

    def publish(self,e):
        # Consumers see only processed state without acquisition timestamp.
        line=f"EMG_STATE,{e['e1_active']},{e['e1_amp']},{e['e2_active']},{e['e2_amp']}\n".encode('ascii')
        for c in list(self.items.values()):c.publish(line)

    def set_connected(self,name,connect):
        if name not in self.items:raise ValueError('Unknown consumer')
        c=self.items[name]
        if connect:c.connect()
        else:c.disconnect()
        return c.info()

    def infos(self):return [c.info() for c in self.items.values()]
    def close(self):
        for c in self.items.values():c.disconnect()
