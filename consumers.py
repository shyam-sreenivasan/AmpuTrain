"""Optional downstream serial destinations; nonblocking, latest-state forwarding."""
import errno, os, queue, termios, threading, tty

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
            except (OSError,ValueError) as exc:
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
            except (OSError,ValueError) as exc:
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

class ConsumerHub:
    def __init__(self,definitions,source_path):
        self.items={x['name']:Consumer(x['name'],x['path'],source_path) for x in definitions}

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
