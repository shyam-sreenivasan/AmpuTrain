import json, subprocess, tempfile, time, unittest, urllib.request, urllib.error
from pathlib import Path
from dashboard import Controller, serve
import threading

ROOT=Path(__file__).parent
class DashboardTest(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  cls.tmp=tempfile.TemporaryDirectory()
  cls.port=str(Path(cls.tmp.name)/'virtual_link')
  cls.sim=subprocess.Popen(['python3',str(ROOT/'virtual_arduino.py'),'--port',cls.port],cwd=ROOT,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
  deadline=time.time()+5
  while not Path(cls.port).is_symlink() and time.time()<deadline:time.sleep(.02)
  assert Path(cls.port).is_symlink()
  cls.controller=Controller(cls.port,Path(cls.tmp.name)/'data',Path(cls.tmp.name)/'defaults.json')
  cls.server=serve(cls.controller,port=0)
  cls.webthread=threading.Thread(target=cls.server.serve_forever,daemon=True);cls.webthread.start()
  cls.url=f'http://127.0.0.1:{cls.server.server_port}'
 @classmethod
 def tearDownClass(cls):
  cls.server.shutdown();cls.server.server_close();cls.controller.close();cls.sim.terminate();cls.sim.wait(timeout=5);cls.tmp.cleanup()
 def request(self,action,payload={}):
  data=json.dumps({'action':action,'payload':payload}).encode()
  req=urllib.request.Request(self.url+'/api/action',data=data,headers={'Content-Type':'application/json'},method='POST')
  return json.load(urllib.request.urlopen(req))
 def state(self):return json.load(urllib.request.urlopen(self.url+'/api/state'))
 def test_1_initial_states_and_defaults(self):
  s=self.state();self.assertFalse(s['connected']);self.assertIsNone(s['session']);self.assertFalse(s['streaming']);self.controller.switch_source('virtual',self.port)
  s=self.state();self.assertTrue(all(x['state']=='DISABLED' for x in s['devices'].values()))
  self.assertEqual(s['configuration']['rate'],100)
  self.assertIn(b'AmpuTrain',urllib.request.urlopen(self.url).read())
 def test_2_config_and_enable(self):
  config={'rate':75,'M1':{'intensity':63,'duration':410},'M2':{'intensity':22,'duration':620}}
  self.assertTrue(self.request('save_defaults',{'configuration':config})['ok'])
  self.assertEqual(self.state()['hardware']['RATE'],'75')
  self.assertEqual(json.loads((Path(self.tmp.name)/'defaults.json').read_text())['M1'],config['M1'])
  self.request('enable',{'device':'E1'});self.request('enable',{'device':'M1'})
  self.assertEqual(self.state()['devices']['E1']['state'],'ENABLED')
 def test_3_live_markers_motor(self):
  self.request('new_session');self.request('live');time.sleep(.15)
  self.request('marker',{'marker':'start'})
  self.request('pulse',{'device':'M1','settings':{'intensity':72,'duration':150}})
  time.sleep(.25)
  self.request('marker',{'marker':'stop'})
  self.request('stop_live')
  folder=next((Path(self.tmp.name)/'data').glob('session_*'))
  self.assertGreater(len((folder/'emg.csv').read_text().splitlines()),5)
  self.assertIn('RECORD_START',(folder/'markers.csv').read_text())
  self.assertIn('RECORD_STOP',(folder/'markers.csv').read_text())
  self.assertIn('M1,ON',(folder/'motor_events.csv').read_text())
  self.assertIn('M1,OFF',(folder/'motor_events.csv').read_text())
  self.assertGreater(len((folder/'emg_state.csv').read_text().splitlines()),2)
 def test_4_disable(self):
  self.request('disable',{'devices':[]})
  self.assertTrue(all(x['state']=='DISABLED' for x in self.state()['devices'].values()))
 def test_5_threshold_and_episode_lock(self):
  self.request('enable',{'device':'E1'})
  cfg={**self.state()['configuration'],'E1':{'min':0,'max':400,'threshold':90}}
  self.request('apply',{'configuration':cfg})
  self.assertEqual(list(map(int,self.controller.app.cmd('GET_EMG','E1')[1:])),[0,400,90])
  self.request('new_session')
  update={'session':self.state()['session'],'device':'E1','threshold':130}
  with self.assertRaises(urllib.error.HTTPError):
   self.request('set_threshold',update)
  self.request('live')
  defaults=self.state()['defaults']
  self.request('set_threshold',update)
  self.request('set_threshold',{**update,'device':'E2','threshold':180})
  for device,expected in [('E1',[0,400,130]),('E2',[0,1023,180])]:
   self.assertEqual(list(map(int,self.controller.app.cmd('GET_EMG',device)[1:])),expected)
  live=self.state()
  self.assertTrue(live['streaming'])
  self.assertEqual(live['configuration']['E1']['threshold'],130)
  self.assertEqual(live['configuration']['E2']['threshold'],180)
  self.assertEqual(live['defaults'],defaults)
  with self.assertRaises(urllib.error.HTTPError):
   self.request('set_threshold',{**update,'threshold':401})
  self.request('marker',{'marker':'start'})
  with self.assertRaises(urllib.error.HTTPError):
   self.request('set_threshold',{**update,'threshold':140})
  with self.assertRaises(urllib.error.HTTPError):
   self.request('apply',{'configuration':{**cfg,'E1':{'min':0,'max':400,'threshold':100}}})
  self.request('marker',{'marker':'stop'})
  self.request('apply',{'configuration':{**cfg,'E1':{'min':0,'max':400,'threshold':100}}})
  self.request('stop_live')
 def test_6_game_receives_emg_and_cues_live_motors(self):
  import os, select
  link=str(Path(self.tmp.name)/'game_link')
  cfg={**self.state()['configuration'],
       'M1':{'intensity':60,'duration':100}, 'M2':{'intensity':40,'duration':100},
       'consumers':[{'name':'Game','path':link},{'name':'Absent','path':str(Path(self.tmp.name)/'absent')}]}
  self.request('save_defaults',{'configuration':cfg})
  self.request('consumer',{'name':'Game','connected':True})
  game=next(x for x in self.state()['consumers'] if x['name']=='Game')
  self.assertEqual(game['state'],'CONNECTED')
  fd=os.open(game['slave'],os.O_RDWR|os.O_NOCTTY|os.O_NONBLOCK)
  try:
   self.request('new_session')
   self.request('enable',{'device':'M1'})
   self.request('live')
   lines=b''
   deadline=time.monotonic()+2
   while b'\n' not in lines and time.monotonic()<deadline:
    if select.select([fd],[],[],.1)[0]:lines+=os.read(fd,4096)
   self.assertRegex(lines,rb'^EMG_STATE,[01],\d+,[01],\d+\n')

   def motor_events():
    return self.controller.app.snapshot()['motor']

   def wait_for(predicate):
    deadline=time.monotonic()+2
    while not predicate():
     self.assertLess(time.monotonic(),deadline)
     time.sleep(.01)

   os.write(fd,b'CUE,2,0\nCUE,0,0\nCUE,0,1\n')
   consumer=self.controller.hub.items['Game']
   wait_for(lambda: consumer.error == 'M2: DEVICE_DISABLED')
   self.assertEqual(motor_events(),[])
   os.write(fd,b'CUE,1')
   os.write(fd,b',0\n')
   wait_for(lambda: [(m['device'],m['event'],m['pwm']) for m in motor_events()]
            == [('M1','ON',153),('M1','OFF',0)])

   self.request('enable',{'device':'M2'})
   os.write(fd,b'CUE,0,1\n')
   wait_for(lambda: len(motor_events()) == 4)
   self.assertEqual([(m['device'],m['event'],m['pwm']) for m in motor_events()][2:],
                    [('M2','ON',102),('M2','OFF',0)])

   os.write(fd,b'CUE,1,1\n')
   wait_for(lambda: len(motor_events()) == 8)
   self.assertCountEqual([(m['device'],m['event']) for m in motor_events()][4:],
                         [('M1','ON'),('M2','ON'),('M1','OFF'),('M2','OFF')])
   self.request('stop_live')
   os.write(fd,b'CUE,1,0\n')
   wait_for(lambda: sum(line == 'CUE,1,0' for line in consumer.cues) == 2)
   self.assertEqual(len(motor_events()),8)
   self.request('consumer',{'name':'Game','connected':False})
   with self.assertRaises(urllib.error.HTTPError):
    self.request('consumer',{'name':'Absent','connected':True})
   self.assertTrue(self.state()['connected'])
  finally:
   os.close(fd)
 def test_7_switch_sources(self):
  alt=str(Path(self.tmp.name)/'alternate')
  sim=subprocess.Popen(['python3',str(ROOT/'virtual_arduino.py'),'--port',alt],cwd=ROOT,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
  try:
   end=time.time()+5
   while not Path(alt).is_symlink() and time.time()<end:time.sleep(.02)
   cfg={**self.state()['configuration'],'sources':{'virtual':self.port,'real':alt}}
   self.request('save_defaults',{'configuration':cfg})
   self.request('switch_source',{'source':'real'})
   self.assertEqual(self.state()['source'],'real')
   self.assertEqual(self.state()['port'],alt)
   self.request('switch_source',{'source':'virtual'})
   self.assertEqual(self.state()['source'],'virtual')
   self.assertEqual(self.state()['port'],self.port)
  finally:sim.terminate();sim.wait(timeout=5)
 def test_8_offline_dashboard(self):
  # Use a separate PTY: two independent serial readers of the SAME port
  # would compete for responses (not a supported configuration).
  dedicated=str(Path(self.tmp.name)/'offline_recovery_port')
  sim=subprocess.Popen(['python3',str(ROOT/'virtual_arduino.py'),'--port',dedicated],cwd=ROOT,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
  offline=Controller(str(Path(self.tmp.name)/'not_here'),Path(self.tmp.name)/'offline_data',Path(self.tmp.name)/'offline_defaults.json')
  try:
   self.assertFalse(offline.state()['connected'])
   self.assertEqual(offline.state()['devices']['E1']['state'],'UNKNOWN')
   deadline=time.time()+5
   while not Path(dedicated).is_symlink() and time.time()<deadline:time.sleep(.02)
   self.assertEqual(offline.switch_source('virtual',dedicated).split(':')[0],'Connected to virtual')
   self.assertTrue(offline.state()['connected'])
  finally:offline.close();sim.terminate();sim.wait(timeout=5)
if __name__=='__main__':unittest.main(verbosity=2)
