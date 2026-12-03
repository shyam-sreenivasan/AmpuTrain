"""BIOE serial-only orchestrator. Identical for PTY simulator and physical Arduino."""
from __future__ import annotations
import argparse,csv,datetime,json,os,select,shlex,termios,threading,time,tty,webbrowser
from collections import deque
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from protocol import parse,PINS,EMGS,MOTORS

DASHBOARD = r'''<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>BIOE Live</title>
<style>body{max-width:1100px;margin:25px auto;padding:0 15px;font:14px system-ui,sans-serif;color:#222}
canvas{width:100%;height:470px;border:1px solid #ccd2dc;border-radius:10px}p{color:#596273}</style></head>
<body><h2>BIOE — Live EMG + Motor Timeline</h2><p id="status">Connecting...</p>
<canvas id="graph"></canvas><p>Blue = E1 · Teal = E2 · Orange = M1 · Purple = M2 · Green/Red = record markers. Last 5 seconds. EMG Y-axis: ADC counts (0–1023). Time and events originate on the connected device.</p>
<script>
const cv=document.getElementById('graph'),ctx=cv.getContext('2d');
function draw(d){const ratio=window.devicePixelRatio||1,W=cv.clientWidth,H=cv.clientHeight;
 const pixelW=Math.round(W*ratio),pixelH=Math.round(H*ratio);
 if(cv.width!==pixelW||cv.height!==pixelH){cv.width=pixelW;cv.height=pixelH;}
 ctx.setTransform(ratio,0,0,ratio,0,0);ctx.clearRect(0,0,W,H);
 const left=62,right=W-15, now=d.latest_us/1e6,begin=Math.max(0,now-5),x=t=>left+(t-begin)/5*(right-left);
 ctx.font='12px system-ui';ctx.fillStyle='#5a6575';
 for(let i=0;i<=5;i++){let t=Math.ceil(begin)+i;if(t>now)break;let xx=x(t);ctx.strokeStyle='#e6e9ef';ctx.beginPath();ctx.moveTo(xx,14);ctx.lineTo(xx,445);ctx.stroke();ctx.fillText(t+'s',xx-9,462)}
 const bands=[{id:'e1',top:20,bottom:163,col:'#2563eb'},{id:'e2',top:171,bottom:314,col:'#0d9488'}];
 for(let b of bands){
  ctx.fillStyle='#222';ctx.fillText(b.id.toUpperCase()+' (ADC)',3,b.top+12);
  ctx.textAlign='right';ctx.font='11px system-ui';
  for(const value of [0,256,512,768,1023]){
   const y=b.bottom-(value/1023)*(b.bottom-b.top);
   ctx.fillStyle='#687386';ctx.fillText(String(value),left-7,y+4);
   ctx.strokeStyle='#edf0f4';ctx.lineWidth=1;ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(right,y);ctx.stroke();
  }
  ctx.textAlign='left';ctx.font='12px system-ui';
  ctx.strokeStyle=b.col;ctx.lineWidth=2;ctx.beginPath();let seen=false;
  for(let s of d.emg){let t=s.t_us/1e6,v=s[b.id];if(t<begin)continue;if(v===null)continue
   let y=b.bottom-v/1023*(b.bottom-b.top);if(!seen)ctx.moveTo(x(t),y);else ctx.lineTo(x(t),y);seen=true}ctx.stroke();}
 for(let m of ['M1','M2']){let y=m==='M1'?365:415,col=m==='M1'?'#d97706':'#9333ea';ctx.fillStyle='#333';ctx.fillText(m,20,y-8);
 ctx.strokeStyle='#ccd2dc';ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(right,y);ctx.stroke();let on=null,duty=0;
 for(let e of d.motor){if(e.device!==m)continue;let t=e.t_us/1e6;if(e.event==='ON'){on=t;duty=e.pwm}
 else if(on!==null){ctx.globalAlpha=.2+.75*duty/255;ctx.fillStyle=col;ctx.fillRect(x(Math.max(on,begin)),y-25,Math.max(1,x(t)-x(Math.max(on,begin))),25);ctx.globalAlpha=1;on=null}}
 if(on!==null){ctx.globalAlpha=.2+.75*duty/255;ctx.fillStyle=col;ctx.fillRect(x(Math.max(on,begin)),y-25,Math.max(1,x(now)-x(Math.max(on,begin))),25);ctx.globalAlpha=1}}
 for(let m of d.markers){let t=m.t_us/1e6;if(t<begin||t>now)continue;let xx=x(t);ctx.strokeStyle=m.event==='RECORD_START'?'#16a34a':'#dc2626';ctx.lineWidth=2;ctx.setLineDash([4,3]);ctx.beginPath();ctx.moveTo(xx,12);ctx.lineTo(xx,440);ctx.stroke();ctx.setLineDash([]);ctx.fillStyle=ctx.strokeStyle;ctx.fillText(m.event==='RECORD_START'?'REC':'END',xx+3,12)}
 document.getElementById('status').textContent=d.session ? `Session: ${d.session} | Samples: ${d.count} | Arduino time: ${now.toFixed(2)}s`:'No active live session — use live in the terminal.';
}
async function tick(){
 try{const r=await fetch('/api/data',{cache:'no-store'});if(!r.ok)throw new Error('HTTP '+r.status);draw(await r.json());}
 catch(err){document.getElementById('status').textContent='Dashboard disconnected';}
 finally{setTimeout(tick,50);}
}
tick();
</script></body></html>'''

class SerialDevice:
    """One reader for ACKs and async events; uses Linux termios for real and PTY TTYs."""
    SPEEDS={9600:termios.B9600,115200:termios.B115200,230400:termios.B230400}
    def __init__(self,port,callback,baud=115200):
        self.callback=callback;self.port=port
        self.fd=os.open(port,os.O_RDWR|os.O_NOCTTY|os.O_NONBLOCK)
        tty.setraw(self.fd)
        attrs=termios.tcgetattr(self.fd)
        attrs[4]=attrs[5]=self.SPEEDS[baud]
        termios.tcsetattr(self.fd,termios.TCSANOW,attrs)
        self.pending={};self.id=0;self.lock=threading.RLock()
        self.running=True;self.rx=bytearray();self.issues=[];self.boot_id=None
        self.reader=threading.Thread(target=self._read,daemon=True);self.reader.start()
    def _read(self):
        while self.running:
            try:
                readable,_,_=select.select([self.fd],[],[],.05)
                if not readable:continue
                b=os.read(self.fd,8192)
                if not b:
                    self.issues.append('Serial EOF');self.running=False;break
                self.rx.extend(b)
                if len(self.rx)>8192 and b'\n' not in self.rx:
                    self.rx.clear();self.issues.append('Oversize frame')
                while b'\n' in self.rx:
                    line,_,rest=self.rx.partition(b'\n');self.rx=bytearray(rest)
                    try:event=parse(line.decode('ascii','replace'))
                    except (ValueError,UnicodeError) as exc:
                        self.issues.append('Parse: '+str(exc));continue
                    if event['type']=='boot':
                        # Initial BOOT is expected and is not a reset of pending commands.
                        changed=self.boot_id is not None and self.boot_id!=event['boot_id']
                        self.boot_id=event['boot_id']
                        if changed:
                            with self.lock:
                                for item in self.pending.values():
                                    item['error']='DEVICE_RESET';item['event'].set()
                    elif event['type']=='ack':
                        with self.lock:
                            item=self.pending.get(event['id'])
                            if item:item['response']=event;item['event'].set()
                    else:self.callback(event)
            except (OSError,ValueError) as exc:
                if self.running:self.issues.append('Serial connection lost: '+str(exc))
                self.running=False
                break
        with self.lock:
            for item in self.pending.values():item['error']='DISCONNECTED';item['event'].set()
    def command(self,op,*args,timeout=2.0):
        with self.lock:
            if not self.running:raise RuntimeError('DISCONNECTED')
            self.id+=1;rid=self.id
            slot={'event':threading.Event(),'response':None,'error':None}
            self.pending[rid]=slot
            frame=','.join(map(str,('CMD',rid,op,*args)))+'\n'
            raw=frame.encode('ascii')
            try:
                offset=0;deadline=time.monotonic()+timeout
                while offset<len(raw):
                    try:n=os.write(self.fd,raw[offset:]);offset+=n
                    except BlockingIOError:
                        if time.monotonic()>deadline:raise TimeoutError('Serial TX busy')
                        time.sleep(.005)
            except Exception:
                self.pending.pop(rid,None);raise
        if not slot['event'].wait(timeout):
            with self.lock:self.pending.pop(rid,None)
            raise TimeoutError(f'Command {rid} ({op}) timed out; outcome unknown, not retried')
        with self.lock:self.pending.pop(rid,None)
        if slot['error']:raise RuntimeError(slot['error'])
        response=slot['response']
        if not response['ok']:raise RuntimeError(response['fields'][0] if response['fields'] else 'ERROR')
        return response['fields']
    def close(self):
        self.running=False
        self.reader.join(timeout=1)
        os.close(self.fd)

class Orchestrator:
    def __init__(self,port,data_dir='data'):
        self.lock=threading.RLock();self.root=Path(data_dir);self.root.mkdir(parents=True,exist_ok=True)
        self.serial=SerialDevice(port,self._on_event)
        self.session=None;self.folder=None;self.files={};self.writers={}
        self.record_open=False;self.marker_finished=False;self.latest_us=0;self.count=0
        self.emg=deque(maxlen=4000);self.motor=deque(maxlen=1000);self.markers=deque(maxlen=1000)
        self.last_seq={};self.server=None;self.server_port=None;self.state_listener=None;self.emg_states=deque(maxlen=500)
    def cmd(self,*args):return self.serial.command(*args)
    def discover(self):
        fields=self.cmd('DISCOVER')
        return [tuple(r.split('|')) for r in fields[0].split(';')]
    def status(self):return self.cmd('STATUS')
    def _on_event(self,e):
        with self.lock:
            if 't_us' in e:self.latest_us=e['t_us']
            if not self.session:return
            typ=e['type']
            if typ=='emg':
                self.emg.append(e);self.count+=1
                self.writers['emg'].writerow({k:e[k] for k in ('t_us','seq','device','value')});self.files['emg'].flush()
                prior=self.last_seq.get(e['device'])
                if prior is not None and e['seq']!=(prior+1)&0xffffffff:self.files['diagnostics'].write(f'GAP {e["device"]} {prior}->{e["seq"]}\n')
                self.last_seq[e['device']]=e['seq']
            elif typ=='calibration':
                self.writers['calibration_events'].writerow({k:e[k] for k in ('t_us','device','min','max','threshold')})
                self.files['calibration_events'].flush()
            elif typ=='emg_state':
                self.emg_states.append(e)
                self.writers['emg_state'].writerow({k:e[k] for k in ('t_us','e1_active','e1_amp','e2_active','e2_amp')})
                self.files['emg_state'].flush()
                if self.state_listener:
                    # A bounded, nonblocking handoff; never write to a consumer port in the serial RX thread.
                    self.state_listener(e)
            elif typ in ('motor','marker','state','session'):
                if typ=='motor':
                    self.motor.append(e)
                    self.writers['motor_events'].writerow({k:e[k] for k in ('t_us','device','event','pwm')});self.files['motor_events'].flush()
                elif typ=='marker':
                    self.markers.append(e)
                    self.writers['markers'].writerow({k:e[k] for k in ('t_us','event')});self.files['markers'].flush()
                self.writers['events'].writerow({'t_us':e.get('t_us'),'type':typ,'device':e.get('device',''),'event':e.get('event',e.get('status','')),'details':json.dumps(e)})
                self.files['events'].flush()
    def start_live(self):
        with self.lock:
            if self.session:raise ValueError('Live session is running')
            sid=datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f');folder=self.root/('session_'+sid);folder.mkdir()
            schemas={'emg':['t_us','seq','device','value'],'emg_state':['t_us','e1_active','e1_amp','e2_active','e2_amp'],'calibration_events':['t_us','device','min','max','threshold'],'motor_events':['t_us','device','event','pwm'], 'markers':['t_us','event'], 'events':['t_us','type','device','event','details']}
            for name,headers in schemas.items():
                f=(folder/(name+'.csv')).open('w',newline='',encoding='utf-8');self.files[name]=f
                self.writers[name]=csv.DictWriter(f,fieldnames=headers);self.writers[name].writeheader()
            self.files['diagnostics']=(folder/'diagnostics.txt').open('w')
            self.emg.clear();self.emg_states.clear();self.motor.clear();self.markers.clear();self.count=0;self.last_seq={};self.record_open=False;self.marker_finished=False
            self.session=sid;self.folder=folder
            meta={'session_id':sid,'started_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'port':self.serial.port,'clock':'device uint32 micros since boot','protocol':1}
            (folder/'session.json').write_text(json.dumps(meta,indent=2))
        try:self.cmd('STREAM','START')
        except Exception:
            self._finish_session('START_FAILED');raise
        return folder
    def mark(self,start):
        if not self.session:raise ValueError('Start live first')
        if self.marker_finished:raise ValueError('This session already has a completed episode')
        if self.record_open==start:raise ValueError('Marker already in this state')
        self.cmd('MARK','RECORD_START' if start else 'RECORD_STOP')
        self.record_open=start
        if not start:self.marker_finished=True
    def _finish_session(self,state):
        with self.lock:
            if not self.session:return None
            folder=self.folder
            metadata=json.loads((folder/'session.json').read_text())
            metadata.update({'ended_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'samples':self.count,'state':state})
            (folder/'session.json').write_text(json.dumps(metadata,indent=2))
            for f in self.files.values():f.close()
            self.files.clear();self.writers.clear();self.session=None;self.folder=None
            return folder
    def stop_live(self):
        if not self.session:raise ValueError('No live session')
        try:
            # Do not fabricate an episode-ending marker when the user stops live.
            self.cmd('STREAM','STOP')
        except Exception:
            self._finish_session('INTERRUPTED')
            raise
        return self._finish_session('CLOSED')
    def snapshot(self):
        with self.lock:
            # Plot format is independent per-channel, no implied simultaneous samples.
            cutoff = self.latest_us - 5_000_000

            emg = [
                {
                    't_us': e['t_us'],
                    'e1': e['value'] if e['device'] == 'E1' else None,
                    'e2': e['value'] if e['device'] == 'E2' else None
                }
                for e in self.emg
                if e['t_us'] >= cutoff
            ]
            return {'session':self.session,'emg':emg,'emg_state':list(self.emg_states),'motor':list(self.motor),'markers':list(self.markers),'count':self.count,'latest_us':self.latest_us}
    def dashboard(self,port=8765):
        if self.server:return f'http://127.0.0.1:{self.server_port}'
        owner=self
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path=='/api/data':payload=json.dumps(owner.snapshot()).encode();mime='application/json'
                elif self.path=='/':payload=DASHBOARD.encode();mime='text/html'
                else:self.send_error(404);return
                self.send_response(200);self.send_header('Content-Type',mime);self.send_header('Content-Length',str(len(payload)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(payload)
            def log_message(self,*args):pass
        self.server=ThreadingHTTPServer(('127.0.0.1',port),Handler);self.server_port=self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        return f'http://127.0.0.1:{self.server_port}'
    def close(self):
        if self.session:
            try:self.stop_live()
            except Exception:self._finish_session('INTERRUPTED')
        try:self.cmd('DISABLE')
        except Exception:pass
        self.serial.close()
        if self.server:self.server.shutdown();self.server.server_close()

class Console:
    def __init__(self,app,open_browser=True):self.app=app;self.context='main';self.open_browser=open_browser
    def help(self):
        print('''BIOE SERIAL TEST CONSOLE
MAIN: discover | status | test_emgs | test_motors | live | disable [E1,E2,M1,M2] | help | exit
EMGS: enable E1 | enable E2 | set rate 100 | back
MOTORS: enable M1 | enable M2 | set M1 intensity 60 | set M1 duration 500 | back
LIVE (starts session, plot and CSV automatically):
  pulse M1 | pulse M2 80 300 | record | record stop | stop live
GLOBAL: discover | status | disable [comma-separated device IDs] | help
Every device starts DISABLED. No repetition logic.''')
    def process(self,line):
        words=shlex.split(line)
        if not words:return True
        op=words[0].lower();a=words[1:]
        if op=='help':self.help();return True
        if op in ('quit','exit'):return False
        if op=='discover':
            print('DEVICE  PIN  STATUS')
            for d,p,s in self.app.discover():print(f'{d:<7} {p:<4} {s}')
            return True
        if op=='status':print('\n'.join(self.app.status()));return True
        if op=='disable':
            targets=[d.strip().upper() for arg in a for d in arg.split(',') if d.strip()]
            if any(d not in PINS for d in targets):raise ValueError('Unknown device')
            self.app.cmd('DISABLE',*targets);print('Disabled:',','.join(targets) or 'ALL');return True
        if op=='back':
            if self.context=='live':raise ValueError('Use stop live first')
            self.context='main';return True
        if op in ('test_emgs','test_motors'):
            if self.context!='main':raise ValueError('Back to main first')
            self.context='emgs' if op=='test_emgs' else 'motors';print('Entered',self.context);return True
        if op=='enable':
            valid=EMGS if self.context=='emgs' else MOTORS if self.context=='motors' else ()
            if len(a)!=1 or a[0].upper() not in valid:raise ValueError('Select valid device in its test context')
            self.app.cmd('ENABLE',a[0].upper());print('Enabled',a[0].upper());return True
        if op=='set':
            if self.context=='emgs' and len(a)==2 and a[0].lower()=='rate':
                self.app.cmd('SET_RATE',int(a[1]));print('Sampling rate:',a[1]);return True
            if self.context=='motors' and len(a)==3 and a[0].upper() in MOTORS and a[1].lower() in ('intensity','duration'):
                self.app.cmd('SET_MOTOR',a[0].upper(),a[1].upper(),int(a[2]));print('Saved',*a);return True
            raise ValueError('Invalid set command')
        if op=='live':
            if self.context!='main' or a:raise ValueError('Use live from main')
            folder=self.app.start_live();self.context='live';print('LIVE / recording:',folder)
            url=self.app.dashboard();print('Dashboard:',url)
            if self.open_browser:webbrowser.open(url)
            return True
        if op=='pulse':
            if self.context!='live' or len(a) not in (1,3):raise ValueError('pulse M1 [intensity duration] in live')
            self.app.cmd('PULSE',a[0].upper(),*(int(x) for x in a[1:]));print('Pulse accepted:',*a);return True
        if op=='record':
            if self.context!='live':raise ValueError('record only in live')
            if not a:self.app.mark(True);print('RECORD_START marker');return True
            if a==['stop']:self.app.mark(False);print('RECORD_STOP marker');return True
            raise ValueError('record or record stop')
        if op=='stop' and a==['live'] and self.context=='live':
            folder=self.app.stop_live();self.context='main';print('Session saved:',folder);return True
        raise ValueError('Unknown command; type help')
    def loop(self):
        print('BIOE serial console | help for commands')
        while True:
            try:
                if not self.process(input(self.context+'> ')):break
            except (KeyboardInterrupt,EOFError):print();break
            except (ValueError,RuntimeError,TimeoutError) as exc:print('ERROR:',exc)

def main():
    pa=argparse.ArgumentParser();pa.add_argument('--port',required=True);pa.add_argument('--data-dir',default='data');pa.add_argument('--script');pa.add_argument('--no-browser',action='store_true');args=pa.parse_args()
    app=Orchestrator(args.port,args.data_dir)
    try:
        cli=Console(app,not args.no_browser)
        if args.script:
            for line in Path(args.script).read_text().splitlines():
                if not line.strip() or line.startswith('#'):continue
                print('>',line)
                if not cli.process(line):break
        else:cli.loop()
    finally:app.close()
if __name__=='__main__':main()
