"""BIOE browser-first controller. One serial contract for virtual and physical Arduino."""
from __future__ import annotations
import argparse, json, threading, webbrowser, time, secrets
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from orchestrator_core import Orchestrator
from consumers import ConsumerHub
from episode_analysis import summarize
from session_history import list_sessions, get_session

DEFAULTS = {
    'rate':100,
    'M1':{'intensity':50,'duration':500},'M2':{'intensity':50,'duration':500},
    'E1':{'min':0,'max':1023,'threshold':200},
    'E2':{'min':0,'max':1023,'threshold':200},
    'sources':{'virtual':'/tmp/bioe_virtual_arduino','real':'/dev/ttyACM0'},
    'consumers':[]
}

def validate(cfg):
    if not isinstance(cfg,dict):raise ValueError('Configuration must be an object')
    merged={**DEFAULTS,**cfg}
    rate=merged['rate']
    if isinstance(rate,bool) or not isinstance(rate,int) or not 10<=rate<=200:raise ValueError('Sample rate must be 10–200 Hz')
    out={'rate':rate}
    for m in ('M1','M2'):
        v=merged[m]
        if not isinstance(v,dict):raise ValueError(f'Missing {m} settings')
        i,d=v.get('intensity'),v.get('duration')
        if any(type(x) is not int for x in (i,d)) or not (0<=i<=100 and 100<=d<=2000):raise ValueError(f'Invalid {m} intensity/duration')
        out[m]={'intensity':i,'duration':d}
    for e in ('E1','E2'):
        v=merged[e]
        if not isinstance(v,dict):raise ValueError(f'Missing {e} calibration')
        mn,mx,th=v.get('min'),v.get('max'),v.get('threshold')
        if any(type(x) is not int for x in (mn,mx,th)) or not (0<=mn<mx<=1023 and mn<=th<=mx):raise ValueError(f'Invalid {e} calibration or threshold')
        out[e]={'min':mn,'max':mx,'threshold':th}
    sources=merged['sources']
    if not isinstance(sources,dict) or any(not isinstance(sources.get(k),str) or not sources[k].startswith('/') for k in ('virtual','real')):raise ValueError('Source ports must be absolute paths')
    out['sources']={k:sources[k] for k in ('virtual','real')}
    consumers=merged['consumers']
    if not isinstance(consumers,list) or len(consumers)>12:raise ValueError('Invalid consumers list')
    names=set();parsed=[]
    for c in consumers:
        if not isinstance(c,dict) or not isinstance(c.get('name'),str) or not isinstance(c.get('path'),str):raise ValueError('Invalid consumer')
        name,path=c['name'],c['path']
        if not (1<=len(name)<=48 and name not in names and path.startswith('/') and len(path)<=200):raise ValueError('Invalid or duplicate consumer name/path')
        names.add(name);parsed.append({'name':name,'path':path})
    out['consumers']=parsed
    return out

class Controller:
    def __init__(self,port,root,config_path,source='virtual'):
        self.lock=threading.RLock()
        self.root=Path(root)
        self.config_path=Path(config_path)
        raw=json.loads(self.config_path.read_text()) if self.config_path.exists() else DEFAULTS
        self.config=validate(raw)
        self.defaults=validate(raw)
        self.source=source
        self.port=port or self.config['sources'][source]
        self.app=None;self.connection_error=''
        self.hub=ConsumerHub(self.config['consumers'], self.port, self.handle_game_cue)
        # Dashboard launch never opens USB or starts hardware. User explicitly connects.


    def handle_game_cue(self, consumer, motors):
        # The PTY reader runs separately from acquisition. Drop cues if an
        # ongoing dashboard operation would delay the feedback.
        if not self.lock.acquire(timeout=0.2):
            return 'Game cue skipped: dashboard busy'
        try:
            if (self.app is None or not self.app.streaming or consumer.stopping.is_set()
                    or self.hub.items.get(consumer.name) is not consumer):
                return ''
            failures = []
            for motor in motors:
                try:
                    self.app.cmd('PULSE', motor)
                except (OSError, RuntimeError) as exc:
                    failures.append(f'{motor}: {exc}')
            return ', '.join(failures)
        finally:
            self.lock.release()

    def apply_config(self,config):
        config=validate(config)
        with self.lock:
            if self.app is None:raise RuntimeError('No Arduino connected')
            if self.app.record_open:raise ValueError('Threshold changes blocked during a marked episode')
            self.app.cmd('SET_RATE',config['rate'])
            for m in ('M1','M2'):
                for key in ('intensity','duration'):
                    self.app.cmd('SET_MOTOR',m,key.upper(),config[m][key])
            # Set in an order that preserves validity for intermediate values.
            for e in ('E1','E2'):
                old=list(map(int,self.app.cmd('GET_EMG',e)[1:]))
                new=config[e]
                # Transition through full safe range before tightening bounds.
                for key,v in (('MIN',0),('MAX',1023),('THRESHOLD',new['threshold']),('MIN',new['min']),('MAX',new['max'])):
                    self.app.cmd('SET_EMG',e,key,v)
            self.config=config
        return config

    def state(self):
        with self.lock:
            status={};issues=[];port=self.port
            if self.app is not None:
                try:
                    fields=self.app.status()
                    for x in fields:
                        if '=' in x:
                            k,v=x.split('=',1);status[k]=v
                    issues=self.app.serial.issues[-5:]
                except (RuntimeError,OSError,TimeoutError) as exc:
                    issues=[str(exc)]
            if self.connection_error:issues.append(self.connection_error)
            return {'devices':{d:{'pin':p,'state':status.get(d,'UNKNOWN')} for d,p in (('E1','A0'),('E2','A1'),('M1','D5'),('M2','D6'))},
                    'hardware':status,'configuration':self.config,'defaults':self.defaults,'session':self.app.session if self.app else None,'streaming':self.app.streaming if self.app else False,
                    'record_open':self.app.record_open if self.app else False,'marker_finished':self.app.marker_finished if self.app else False,'port':port,'source':self.source,
                    'connected':bool(status),'consumers':self.hub.infos(),'issues':issues}

    def switch_source(self, source, port_override=None):
        if source not in ('virtual', 'real'):
            raise ValueError('Unknown source')
        new_port = port_override or (self.port if source == self.source else self.config['sources'][source])
        if self.app is not None and self.app.session:
            raise ValueError('Close the session before changing Arduino source')
        if self.app is not None and self.app.serial.running and new_port == self.port:
            return f'Already connected to {source}: {new_port}'
        # Disconnect the old reader before attempting another port.
        if self.app is not None:
            self.app.close()
            self.app = None
        self.hub.close()
        try:
            other = Orchestrator(new_port, self.root)
            fields = other.status()
            if 'STREAM=ON' in fields:
                # A previous Python process may have crashed, leaving Arduino streaming.
                # Stop the stale acquisition; never start another stream implicitly.
                other.cmd('STREAM', 'STOP')
            # No ENABLE or STREAM START commands are sent during connection.
            self.app = other
            self.port, self.source = new_port, source
            self.hub = ConsumerHub(self.config['consumers'], new_port, self.handle_game_cue)
            self.app.state_listener = self.hub.publish
            self.connection_error = ''
            return f'Connected to {source}: {new_port}; streaming OFF'
        except Exception as exc:
            if 'other' in locals():
                other.close()
            self.connection_error = str(exc)
            raise

    def act(self,action,payload):
        with self.lock:
            if action=='restore_defaults':
                if self.app is None:raise RuntimeError('No Arduino connected')
                if self.app.session:raise ValueError('Stop the current session first')
                self.apply_config(self.defaults)
                return 'Saved defaults restored for new session'
            if action=='consumer':
                info=self.hub.set_connected(payload.get('name'),bool(payload.get('connected')))
                return f"{info['name']}: {info['state']}"
            if action=='switch_source':return self.switch_source(payload['source'])
            if action=='disconnect':
                if self.app is not None and self.app.session:raise ValueError('Stop and save the session before disconnecting')
                self.hub.close()
                if self.app is not None:self.app.close();self.app=None
                self.connection_error=''
                return 'Arduino disconnected'
            if self.app is None and action not in ('save_defaults',):raise RuntimeError('No Arduino connected; select a source')
            if action=='enable':
                d=payload.get('device','')
                if d not in ('E1','E2','M1','M2'):raise ValueError('Invalid device')
                self.app.cmd('ENABLE',d);return f'{d} enabled'
            if action=='disable':
                ds=payload.get('devices',[])
                if not isinstance(ds,list) or len(ds)!=len(set(ds)) or any(d not in ('E1','E2','M1','M2') for d in ds):raise ValueError('Invalid device list')
                self.app.cmd('DISABLE',*ds);return 'All devices disabled' if not ds else 'Disabled '+','.join(ds)
            if action=='apply':
                cfg=validate({**self.config,**payload['configuration']})
                self.apply_config(cfg);return 'Configuration applied; defaults unchanged'
            if action == 'set_threshold':
                if not self.app.streaming or payload.get('session') != self.app.session:
                    raise ValueError('Start Live in the current session before adjusting thresholds')
                if self.app.record_open:
                    raise ValueError('Threshold changes blocked during a marked episode')
                device, threshold = payload.get('device'), payload.get('threshold')
                if device not in ('E1', 'E2'):
                    raise ValueError('Invalid EMG device')
                calibration = self.config[device]
                if type(threshold) is not int or not calibration['min'] <= threshold <= calibration['max']:
                    raise ValueError(f'Invalid {device} threshold for its calibration range')
                self.app.cmd('SET_EMG', device, 'THRESHOLD', threshold)
                self.config = {**self.config, device: {**calibration, 'threshold': threshold}}
                return f'{device} threshold set to {threshold} ADC'
            if action=='save_defaults':
                cfg=validate({**self.config,**payload['configuration']})
                if cfg['consumers']!=self.config['consumers'] and any(c.fd is not None for c in self.hub.items.values()):
                    raise ValueError('Disconnect consumers before changing their definitions')
                if self.app is not None:self.apply_config(cfg)
                if cfg['consumers']!=list({'name':v.name,'path':v.path} for v in self.hub.items.values()):
                    self.hub.close();self.hub=ConsumerHub(cfg['consumers'], self.port, self.handle_game_cue)
                    if self.app is not None:self.app.state_listener=self.hub.publish
                self.config_path.parent.mkdir(parents=True,exist_ok=True)
                temp=self.config_path.with_suffix('.tmp');temp.write_text(json.dumps(cfg,indent=2)+'\n');temp.replace(self.config_path)
                self.defaults=cfg
                return 'Defaults saved and applied'
            if action in ('pulse','pulse_both'):
                if action=='pulse':
                    m=payload.get('device');settings=payload.get('settings')
                    if m not in ('M1','M2'):raise ValueError('Invalid motor')
                    if settings is None:self.app.cmd('PULSE',m)
                    else:
                        cfg=validate({**self.config,m:settings});v=cfg[m]
                        self.app.cmd('PULSE',m,v['intensity'],v['duration'])
                    return m+' pulse accepted'
                cfg=validate({**self.config,**payload.get('settings',{})})
                responses=[]
                for m in ('M1','M2'):
                    try:self.app.cmd('PULSE',m,cfg[m]['intensity'],cfg[m]['duration']);responses.append(m+' accepted')
                    except Exception as exc:responses.append(m+' failed: '+str(exc))
                if any('failed' in x for x in responses):raise ValueError('; '.join(responses))
                return '; '.join(responses)
            if action=='new_session':
                folder = self.app.new_session()
                meta_file = folder/'session.json'
                meta = json.loads(meta_file.read_text())
                meta['calibration_at_start'] = {e:self.config[e] for e in ('E1','E2')}
                meta['motors_at_start'] = {m:self.config[m] for m in ('M1','M2')}
                meta['rate_at_start'] = self.config['rate']
                meta_file.write_text(json.dumps(meta,indent=2))
                return 'Session opened (Live OFF): '+folder.name
            if action=='live':
                self.app.start_live()
                return 'Live acquisition started'
            if action=='stop_live':return 'Session saved: '+self.app.stop_live().name
            if action=='marker':
                k=payload.get('marker')
                if k not in ('start','stop'):raise ValueError('Invalid marker')
                self.app.mark(k=='start')
                if k=='start' and self.app.folder:
                    file=self.app.folder/'session.json'
                    meta=json.loads(file.read_text())
                    meta['episode_configuration']={'rate':self.config['rate'],'calibration':{e:self.config[e].copy() for e in ('E1','E2')},'motors':{m:self.config[m].copy() for m in ('M1','M2')}}
                    file.write_text(json.dumps(meta,indent=2))
                return 'RECORD_'+('START' if k=='start' else 'STOP')+' marker added'
            raise ValueError('Unknown action')

    def close(self):
        self.hub.close()
        if self.app is not None:self.app.close()

def serve(controller,host='127.0.0.1',port=8765):
    static=Path(__file__).with_name('dashboard.html').read_bytes()
    class Handler(BaseHTTPRequestHandler):
        def reply(self,obj,code=200):
            data=json.dumps(obj).encode()
            self.send_response(code)
            self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Length',str(len(data)))
            self.end_headers()
            try:self.wfile.write(data)
            except (BrokenPipeError,ConnectionResetError):pass
        def do_GET(self):
            route=urlsplit(self.path).path
            try:
                if route=='/':
                    self.send_response(200)
                    self.send_header('Content-Type','text/html; charset=utf-8')
                    self.send_header('Content-Length',str(len(static)))
                    self.send_header('Cache-Control','no-store')
                    self.end_headers();self.wfile.write(static)
                elif route=='/api/state':self.reply(controller.state())
                elif route=='/api/data':self.reply(controller.app.snapshot() if controller.app else {'emg':[],'emg_state':[],'motor':[],'markers':[],'latest_us':0,'count':0,'session':None})
                elif route=='/api/episodes':self.reply({'episodes':summarize(controller.app.folder if controller.app else None)})
                elif route=='/api/sessions':self.reply(list_sessions(controller.root))
                elif route=='/api/session':
                    from urllib.parse import parse_qs
                    identifier=parse_qs(urlsplit(self.path).query).get('id',[''])[0]
                    self.reply(get_session(controller.root,identifier))
                else:self.reply({'error':'Not found'},404)
            except Exception as exc:self.reply({'error':str(exc)},503)
        def do_POST(self):
            if urlsplit(self.path).path!='/api/action':return self.reply({'error':'Not found'},404)
            origin=self.headers.get('Origin')
            # Browser clients are local-only. Reject cross-origin writes.
            if origin and origin not in (f'http://127.0.0.1:{self.server.server_port}',f'http://localhost:{self.server.server_port}'):
                return self.reply({'error':'Cross-origin request rejected'},403)
            if self.headers.get('Content-Type','').split(';')[0].strip()!='application/json':return self.reply({'error':'JSON only'},415)
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=8192:raise ValueError('Invalid request size')
                request=json.loads(self.rfile.read(length))
                result=controller.act(request.get('action'),request.get('payload',{}))
                self.reply({'ok':True,'message':result})
            except (ValueError,KeyError,TypeError,RuntimeError,TimeoutError,OSError) as exc:self.reply({'ok':False,'error':str(exc)},400)
        def log_message(self,*args):pass
    server=ThreadingHTTPServer((host,port),Handler)
    return server

def main():
    ap=argparse.ArgumentParser(description='BIOE web dashboard; same serial protocol for virtual and real Arduino')
    ap.add_argument('--port',default=None,help='Override selected serial source')
    ap.add_argument('--source',choices=['virtual','real'],default='virtual')
    ap.add_argument('--web-port',type=int,default=8765)
    ap.add_argument('--data-dir',default='data')
    ap.add_argument('--config',default='config/defaults.json')
    ap.add_argument('--no-browser',action='store_true')
    args=ap.parse_args()
    control=Controller(args.port,args.data_dir,args.config,args.source)
    server=None
    try:
        server=serve(control,port=args.web_port)
        url=f'http://127.0.0.1:{server.server_port}'
        print(f'BIOE dashboard: {url}  |  device: {args.port}',flush=True)
        if not args.no_browser:webbrowser.open(url)
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:pass
    finally:
        if server:server.server_close()
        control.close()

if __name__=='__main__':main()
