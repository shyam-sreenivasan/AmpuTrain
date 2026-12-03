"""Real PTY/serial boundary and read-only history lifecycle tests."""
import json,subprocess,tempfile,time,unittest
from pathlib import Path
from dashboard import Controller
from session_history import list_sessions,get_session
HERE=Path(__file__).resolve().parent

class Lifecycle(unittest.TestCase):
    def test_incomplete_and_valid_and_marker_lock(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);port=str(root/'virtual')
            sim=subprocess.Popen(['python3',str(HERE/'virtual_arduino.py'),'--port',port],cwd=HERE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            c=None
            try:
                deadline=time.monotonic()+5
                while not Path(port).exists() and time.monotonic()<deadline:time.sleep(.03)
                c=Controller(port,root/'data',root/'defaults.json')
                c.switch_source('virtual',port)
                c.act('enable',{'device':'E1'})
                c.act('enable',{'device':'E2'})
                c.act('new_session',{})
                c.act('live',{})
                time.sleep(.12)
                c.act('marker',{'marker':'start'})
                time.sleep(.08)
                c.act('stop_live',{})
                info=list_sessions(root/'data')
                self.assertEqual(info['overview']['total'],1)
                self.assertEqual(info['overview']['valid_episodes'],0)
                c.act('new_session',{})
                c.act('live',{})
                time.sleep(.12)
                c.act('marker',{'marker':'start'})
                time.sleep(.15)
                c.act('marker',{'marker':'stop'})
                with self.assertRaises(ValueError):c.act('marker',{'marker':'start'})
                with self.assertRaises(ValueError):c.act('marker',{'marker':'stop'})
                c.act('stop_live',{})
                info=list_sessions(root/'data')
                self.assertEqual(info['overview']['total'],2)
                self.assertEqual(info['overview']['valid_episodes'],1)
                valid=[s for s in info['sessions'] if s['valid_episode']][0]
                detail=get_session(root/'data',valid['id'])
                self.assertTrue(detail['completed'])
                self.assertIn('episode_configuration',json.loads((root/'data'/valid['id']/'session.json').read_text()))
                self.assertGreater(len(detail['timeline']['emg']),0)
            finally:
                if c:c.close()
                sim.terminate();sim.wait(timeout=5)
if __name__=='__main__':unittest.main()
