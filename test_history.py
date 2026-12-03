import csv, json, tempfile, unittest
from pathlib import Path
from session_history import analyze_session, list_sessions

class HistoryTest(unittest.TestCase):
    def create(self,root,sid,markers):
        folder=root/('session_'+sid);folder.mkdir()
        (folder/'session.json').write_text(json.dumps({'session_id':sid,'started_utc':'2026-12-02T12:00:00Z','ended_utc':'2026-12-02T12:01:00Z','state':'CLOSED','samples':4,'rate_at_start':100,'calibration_at_start':{'E1':{'threshold':200}},'motors_at_start':{'M1':{'duration':500}}}))
        samples={'markers':(['t_us','event'],markers),
                 'motor_events':(['t_us','device','event','pwm'],[{'t_us':1100000,'device':'M1','event':'ON','pwm':128},{'t_us':1600000,'device':'M1','event':'OFF','pwm':0}]),
                 'emg_state':(['t_us','e1_active','e1_amp','e2_active','e2_amp'],[{'t_us':1050000,'e1_active':0,'e1_amp':5,'e2_active':0,'e2_amp':4},{'t_us':1250000,'e1_active':1,'e1_amp':75,'e2_active':0,'e2_amp':8}]),
                 'emg':(['t_us','seq','device','value'],[{'t_us':1250000,'seq':1,'device':'E1','value':500}])}
        for name,(head,values) in samples.items():
            with (folder/(name+'.csv')).open('w',newline='') as f:
                w=csv.DictWriter(f,fieldnames=head);w.writeheader();w.writerows(values)
        return folder
    def test_valid_episode_and_response(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);folder=self.create(root,'001',[{'t_us':1000000,'event':'RECORD_START'},{'t_us':3000000,'event':'RECORD_STOP'}]);s=analyze_session(folder,True)
            self.assertTrue(s['valid_episode']);self.assertEqual(s['stats']['cue_counts']['M1_only'],1);self.assertEqual(s['stats']['response_rate_pct'],100.0);self.assertEqual(s['stats']['mean_latency_ms'],150.0)
            self.assertEqual(list_sessions(root)['overview']['valid_episodes'],1)
    def test_incomplete_not_episode(self):
        with tempfile.TemporaryDirectory() as d:
            folder=self.create(Path(d),'002',[{'t_us':1000000,'event':'RECORD_START'}]);s=analyze_session(folder)
            self.assertFalse(s['valid_episode']);self.assertIsNone(s['stats'])
    def test_extra_markers_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            folder=self.create(Path(d),'003',[{'t_us':1000000,'event':'RECORD_START'},{'t_us':2000000,'event':'RECORD_STOP'},{'t_us':2500000,'event':'RECORD_START'}]);self.assertFalse(analyze_session(folder)['valid_episode'])
if __name__=='__main__':unittest.main()
