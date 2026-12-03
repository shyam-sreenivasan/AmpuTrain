"""Separate-process serial-level virtual Arduino for Linux. No orchestrator imports."""
import argparse, errno, math, os, pty, random, select, signal, threading, time, tty
from pathlib import Path
from protocol import PINS, EMGS, MOTORS, PROTOCOL_VERSION

class Device:
    def __init__(self,fd):
        self.fd=fd
        self.epoch_ns=time.monotonic_ns()
        self.boot_id=str(int(time.time()*1000))
        self.enabled={d:False for d in PINS}
        self.intensity={m:50 for m in MOTORS};self.duration={m:500 for m in MOTORS}
        self.pwm={m:0 for m in MOTORS};self.motor_deadline={m:None for m in MOTORS}
        self.rate=100;self.streaming=False;self.episode_active=False;self.seq={e:0 for e in EMGS}
        self.calibration={e:{'min':0,'max':1023,'threshold':200} for e in EMGS}
        self.latest_adc={e:0 for e in EMGS};self.state_rate=20;self.next_state=time.monotonic()
        self.rng=random.Random(7);self.next_sample=time.monotonic()
        self.rx=bytearray();self.pending=[]
        self.running=True
        self.send(f'BOOT,{PROTOCOL_VERSION},{self.boot_id}')

    def micros(self):return ((time.monotonic_ns()-self.epoch_ns)//1000)&0xffffffff
    def send(self,message):
        # Nonblocking PTY; queue output rather than stalling ADC or motor timing.
        self.pending.append((message+'\n').encode('ascii'))
    def flush(self):
        while self.pending:
            try:n=os.write(self.fd,self.pending[0])
            except (BlockingIOError,OSError) as exc:
                if isinstance(exc,OSError) and exc.errno==errno.EIO:return
                return
            if n==len(self.pending[0]):self.pending.pop(0)
            else:self.pending[0]=self.pending[0][n:];return
    def ack(self,req,*fields):self.send(','.join(('ACK',req,'OK',*map(str,fields))))
    def err(self,req,code):self.send(f'ACK,{req},ERR,{code}')
    def state(self,device):self.send(f'STATE,{self.micros()},{device},{"ENABLED" if self.enabled[device] else "DISABLED"}')
    def pwm_write(self,motor,pwm):
        if self.pwm[motor]==pwm:return
        self.pwm[motor]=pwm
        self.send(f'MOTOR,{self.micros()},{motor},{"ON" if pwm else "OFF"},{pwm}')
    def stop_motor(self,motor):
        self.motor_deadline[motor]=None
        self.pwm_write(motor,0)
    def dispatch(self,line):
        p=line.strip().split(',');req=p[1] if len(p)>1 else '0'
        if len(p)<3 or p[0]!='CMD' or not req.isdigit():
            self.err(req if req.isdigit() else '0','MALFORMED_COMMAND');return
        op=p[2].upper();a=p[3:]
        try:
            if op=='DISCOVER' and not a:
                rows=['|'.join((d,PINS[d],'ENABLED' if self.enabled[d] else 'DISABLED')) for d in PINS]
                self.ack(req,';'.join(rows));return
            if op=='STATUS' and not a:
                fields=['RATE='+str(self.rate),'STREAM='+('ON' if self.streaming else 'OFF')]
                fields += [d+'='+('ENABLED' if self.enabled[d] else 'DISABLED') for d in PINS]
                for m in MOTORS:fields += [m+'_INT='+str(self.intensity[m]),m+'_DUR='+str(self.duration[m]),m+'_PWM='+str(self.pwm[m])]
                self.ack(req,*fields);return
            if op=='ENABLE' and len(a)==1:
                d=a[0]
                if d not in PINS:raise ValueError('INVALID_DEVICE')
                self.enabled[d]=True;self.ack(req);self.state(d);return
            if op=='DISABLE':
                ds=tuple(PINS) if not a else tuple(a)
                if any(d not in PINS for d in ds) or len(set(ds))!=len(ds):raise ValueError('INVALID_DEVICE')
                for d in ds:
                    if d in MOTORS:self.stop_motor(d)
                    self.enabled[d]=False;self.state(d)
                self.ack(req);return
            if op=='GET_EMG' and len(a)==1:
                e=a[0]
                if e not in EMGS:raise ValueError('INVALID_DEVICE')
                c=self.calibration[e];self.ack(req,e,c['min'],c['max'],c['threshold']);return
            if op=='SET_EMG' and len(a)==3:
                e,field,value=a[0],a[1].lower(),int(a[2])
                if e not in EMGS:raise ValueError('INVALID_DEVICE')
                if self.episode_active:raise ValueError('EPISODE_ACTIVE')
                if field not in ('min','max','threshold') or not 0<=value<=1023:raise ValueError('INVALID_ARGUMENT')
                c=dict(self.calibration[e]);c[field]=value
                if not c['min']<c['max'] or not c['min']<=c['threshold']<=c['max']:raise ValueError('INVALID_ARGUMENT')
                self.calibration[e]=c;self.ack(req);self.send(f"CAL,{self.micros()},{e},{c['min']},{c['max']},{c['threshold']}");return
            if op=='SET_RATE' and len(a)==1:
                rate=int(a[0]);
                if not 10<=rate<=200:raise ValueError('INVALID_ARGUMENT')
                self.rate=rate;self.next_sample=time.monotonic();self.ack(req);return
            if op=='SET_MOTOR' and len(a)==3:
                m,k,v=a[0],a[1].upper(),int(a[2])
                if m not in MOTORS:raise ValueError('INVALID_DEVICE')
                if k=='INTENSITY' and 0<=v<=100:self.intensity[m]=v
                elif k=='DURATION' and 100<=v<=2000:self.duration[m]=v
                else:raise ValueError('INVALID_ARGUMENT')
                self.ack(req);return
            if op=='PULSE' and len(a) in (1,3):
                m=a[0]
                if m not in MOTORS:raise ValueError('INVALID_DEVICE')
                if not self.enabled[m]:raise ValueError('DEVICE_DISABLED')
                if self.motor_deadline[m] is not None:raise ValueError('DEVICE_BUSY')
                pct,dur=(self.intensity[m],self.duration[m]) if len(a)==1 else (int(a[1]),int(a[2]))
                if not (1<=pct<=100 and 100<=dur<=2000):raise ValueError('INVALID_ARGUMENT')
                self.pwm_write(m,round(pct*255/100));self.motor_deadline[m]=time.monotonic()+dur/1000
                self.ack(req);return
            if op=='STREAM' and len(a)==1:
                if a[0]=='START':
                    if self.streaming:raise ValueError('INVALID_STATE')
                    self.streaming=True;self.episode_active=False;self.next_sample=time.monotonic();self.next_state=time.monotonic();self.ack(req)
                    self.send(f'SESSION,{self.micros()},START');return
                if a[0]=='STOP':
                    if not self.streaming:raise ValueError('INVALID_STATE')
                    self.streaming=False;self.episode_active=False
                    for m in MOTORS:self.stop_motor(m)
                    self.send(f'SESSION,{self.micros()},STOP');self.ack(req);return
            if op=='MARK' and len(a)==1:
                if not self.streaming:raise ValueError('INVALID_STATE')
                if a[0] not in ('RECORD_START','RECORD_STOP'):raise ValueError('INVALID_ARGUMENT')
                if a[0]=='RECORD_START':
                    if self.episode_active:raise ValueError('INVALID_STATE')
                    self.episode_active=True
                else:
                    if not self.episode_active:raise ValueError('INVALID_STATE')
                    self.episode_active=False
                self.send(f'MARK,{self.micros()},{a[0]}');self.ack(req);return
            raise ValueError('INVALID_COMMAND')
        except (TypeError,ValueError) as exc:
            code=str(exc)
            if code not in ('INVALID_DEVICE','INVALID_ARGUMENT','INVALID_STATE','INVALID_COMMAND','DEVICE_DISABLED','DEVICE_BUSY','EPISODE_ACTIVE'):code='INVALID_ARGUMENT'
            self.err(req,code)

    def tick(self):
        now=time.monotonic()
        for m in MOTORS:
            if self.motor_deadline[m] is not None and now>=self.motor_deadline[m]:self.stop_motor(m)
        if self.streaming and now>=self.next_sample:
            step=1/self.rate
            # Do not generate false historical samples after long scheduler stalls.
            self.next_sample=now+step if now-self.next_sample>step else self.next_sample+step
            for idx,e in enumerate(EMGS):
                if not self.enabled[e]:continue
                value=round(62+idx*12+65*max(0,math.sin(now*(1.7+idx*.3)-idx))**6+self.rng.gauss(0,4))
                value=max(0,min(1023,value))
                self.latest_adc[e]=value
                self.seq[e]=(self.seq[e]+1)&0xffffffff
                self.send(f'EMG,{self.micros()},{self.seq[e]},{e},{value}')
        if self.streaming and now>=self.next_state:
            self.next_state=now+1/self.state_rate
            fields=[]
            for e in EMGS:
                if not self.enabled[e]:fields.extend((0,0));continue
                val=self.latest_adc[e];c=self.calibration[e]
                amp=min(100,max(0,round((val-c['min'])*100/(c['max']-c['min']))))
                active=int(val>=c['threshold'])
                fields.extend((active,amp))
            self.send('EMG_STATE,'+str(self.micros())+','+','.join(map(str,fields)))

    def loop(self):
        os.set_blocking(self.fd,False)
        while self.running:
            r,_,_=select.select([self.fd],[],[],0.002)
            if r:
                try:b=os.read(self.fd,8192)
                except OSError as exc:
                    if exc.errno==errno.EIO:b=b''
                    else:raise
                self.rx.extend(b)
                if len(self.rx)>4096 and b'\n' not in self.rx:self.rx.clear()
                while b'\n' in self.rx:
                    line,_,remaining=self.rx.partition(b'\n');self.rx=bytearray(remaining)
                    if len(line)<512:self.dispatch(line.decode('ascii','replace').strip())
            self.tick();self.flush()

def main():
    pa=argparse.ArgumentParser();pa.add_argument('--port',default='/tmp/bioe_virtual_arduino');args=pa.parse_args()
    master,slave=pty.openpty();tty.setraw(slave)
    target=os.ttyname(slave);link=Path(args.port)
    if link.is_symlink():link.unlink()
    elif link.exists():raise SystemExit('Refusing to overwrite '+str(link))
    link.symlink_to(target)
    device=Device(master)
    def shutdown(*_):device.running=False
    signal.signal(signal.SIGTERM,shutdown);signal.signal(signal.SIGINT,shutdown)
    print(f'Virtual Arduino ready: {link} -> {target}',flush=True)
    try:device.loop()
    finally:
        for m in MOTORS:device.stop_motor(m)
        os.close(master);os.close(slave)
        if link.is_symlink() and os.readlink(link)==target:link.unlink()
if __name__=='__main__':main()
