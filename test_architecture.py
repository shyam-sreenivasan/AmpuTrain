"""Contract regression tests: Arduino owns hardware; Python owns episodes."""
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from dashboard import Controller
from session_history import list_sessions

HERE = Path(__file__).resolve().parent


class Architecture(unittest.TestCase):
    def test_explicit_connection_streaming_and_python_markers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            port = str(root / 'device')
            sim = subprocess.Popen(['python3', str(HERE/'virtual_arduino.py'), '--port', port],
                                   cwd=HERE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            c = None
            try:
                deadline = time.monotonic() + 5
                while not Path(port).is_symlink() and time.monotonic() < deadline:
                    time.sleep(.02)
                c = Controller(port, root/'data', root/'defaults.json')
                self.assertIsNone(c.app)  # No implicit connection.
                c.switch_source('virtual', port)
                self.assertIn('STREAM=OFF', c.app.status())
                self.assertIsNone(c.app.session)
                c.act('enable', {'device': 'E1'})
                c.act('enable', {'device': 'E2'})
                c.act('new_session', {})
                self.assertFalse(c.app.streaming)
                self.assertIn('STREAM=OFF', c.app.status())
                self.assertEqual(c.app.snapshot()['count'], 0)
                with self.assertRaises(ValueError):
                    c.act('marker', {'marker': 'start'})
                c.act('live', {})
                time.sleep(.22)
                self.assertIn('STREAM=ON', c.app.status())
                self.assertGreater(c.app.snapshot()['count'], 10)
                self.assertTrue(c.app.snapshot()['emg'])
                # Firmware never sees MARK; it is rejected while Python marks independently.
                with self.assertRaisesRegex(RuntimeError, 'INVALID_COMMAND'):
                    c.app.cmd('MARK', 'RECORD_START')
                c.act('marker', {'marker': 'start'})
                with self.assertRaises(ValueError):
                    c.act('apply', {'configuration': c.config})
                time.sleep(.12)
                c.act('marker', {'marker': 'stop'})
                self.assertIn('STREAM=ON', c.app.status())
                c.act('stop_live', {})
                self.assertIn('STREAM=OFF', c.app.status())
                sessions = list_sessions(root/'data')
                self.assertEqual(sessions['overview']['valid_episodes'], 1)
                folder = next((root/'data').glob('session_*'))
                marks = (folder/'markers.csv').read_text()
                self.assertIn('RECORD_START', marks)
                self.assertIn('RECORD_STOP', marks)
                metadata = json.loads((folder/'session.json').read_text())
                self.assertEqual(metadata['episode_markers_owner'], 'Python')
            finally:
                if c:
                    c.close()
                sim.terminate()
                sim.wait(timeout=5)

    def test_no_live_session_can_close_without_markers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            port = str(root / 'device')
            sim = subprocess.Popen(['python3', str(HERE/'virtual_arduino.py'), '--port', port],
                                   cwd=HERE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            c = None
            try:
                deadline = time.monotonic() + 5
                while not Path(port).is_symlink() and time.monotonic() < deadline:
                    time.sleep(.02)
                c = Controller(port, root/'data', root/'defaults.json')
                c.switch_source('virtual', port)
                c.act('new_session', {})
                c.act('stop_live', {})
                self.assertEqual(list_sessions(root/'data')['overview']['valid_episodes'], 0)
                self.assertIn('STREAM=OFF', c.app.status())
            finally:
                if c:
                    c.close()
                sim.terminate()
                sim.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
