import os
import socket
import threading
import time
import unittest

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

import emg_input
from emg_input import ActionDecoder, EmgInput, SimulatedEmg, SocketTransport, parse_emg_state


class ParseTests(unittest.TestCase):
    def test_valid(self):
        s = parse_emg_state("EMG_STATE,1,80,0,15\n")
        self.assertEqual((s.e1_active, s.e1_amp, s.e2_active, s.e2_amp), (True, 80, False, 15))

    def test_bytes_and_crlf(self):
        self.assertIsNotNone(parse_emg_state(b"EMG_STATE,0,10,1,70\r\n"))

    def test_amplitude_is_clamped(self):
        s = parse_emg_state("EMG_STATE,1,140,0,-5")
        self.assertEqual((s.e1_amp, s.e2_amp), (100, 0))

    def test_malformed_lines_are_ignored(self):
        for bad in ("", "hello", "EMG_STATE,1,80,0", "EMG_STATE,1,80,0,15,9", "EMG_STATE,2,80,0,15",
                    "EMG_STATE,a,80,0,15", "EMG_STATE,1,x,0,15", "STATE,1,80,0,15"):
            self.assertIsNone(parse_emg_state(bad), bad)


class DecoderTests(unittest.TestCase):
    def setUp(self):
        self.d = ActionDecoder(window=0.1)

    def run_steps(self, steps):
        """steps: (time, e1, e2); returns [(time, action)] for the actions fired."""
        out = []
        for t, e1, e2 in steps:
            a = self.d.update(e1, e2, t)
            if a:
                out.append((t, a))
        return out

    def test_neutral_does_nothing(self):
        self.assertEqual(self.run_steps([(0, 0, 0), (1, 0, 0)]), [])

    def test_e1_alone_hops_after_window(self):
        fired = self.run_steps([(0.00, 1, 0), (0.05, 1, 0), (0.10, 1, 0), (0.20, 1, 0)])
        self.assertEqual(fired, [(0.10, "hop")])

    def test_e2_alone_ducks_after_window(self):
        self.assertEqual(self.run_steps([(0.0, 0, 1), (0.1, 0, 1)]), [(0.1, "duck")])

    def test_both_at_once_eats_immediately(self):
        self.assertEqual(self.run_steps([(0.0, 1, 1)]), [(0.0, "eat")])

    def test_second_muscle_joining_inside_window_eats_not_hops(self):
        self.assertEqual(self.run_steps([(0.00, 1, 0), (0.06, 1, 1), (0.30, 1, 1)]), [(0.06, "eat")])

    def test_second_muscle_after_window_gives_single_action_only(self):
        fired = self.run_steps([(0.00, 1, 0), (0.10, 1, 0), (0.15, 1, 1), (0.50, 1, 1)])
        self.assertEqual(fired, [(0.10, "hop")])     # no extra eat until the player relaxes

    def test_short_pulse_released_inside_window_still_counts(self):
        self.assertEqual(self.run_steps([(0.00, 0, 1), (0.04, 0, 1), (0.06, 0, 0)]), [(0.06, "duck")])

    def test_held_contraction_fires_once_then_rearms_on_neutral(self):
        fired = self.run_steps([(0.0, 1, 0), (0.1, 1, 0), (1.0, 1, 0), (2.0, 1, 0),
                                (2.1, 0, 0), (3.0, 1, 0), (3.1, 1, 0)])
        self.assertEqual(fired, [(0.1, "hop"), (3.1, "hop")])

    def test_eat_held_fires_once(self):
        fired = self.run_steps([(0.0, 1, 1), (0.5, 1, 1), (1.0, 1, 1), (1.1, 0, 0), (1.2, 1, 1)])
        self.assertEqual(fired, [(0.0, "eat"), (1.2, "eat")])


class SocketRoundTripTests(unittest.TestCase):
    def setUp(self):
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.conn = None
        self.accepted = threading.Event()

        def accept():
            self.conn, _ = self.server.accept()
            self.conn.settimeout(2)
            self.accepted.set()

        threading.Thread(target=accept, daemon=True).start()
        self.emg = EmgInput(SocketTransport("127.0.0.1", self.port), stale_after=0.3)
        self.emg.start()
        self.assertTrue(self.accepted.wait(2))

    def tearDown(self):
        self.emg.stop()
        for s in (self.conn, self.server):
            if s:
                s.close()

    def wait_for(self, cond, timeout=2.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def test_state_arrives_and_goes_stale(self):
        self.conn.sendall(b"EMG_STATE,1,80,0,15\n")
        self.assertTrue(self.wait_for(lambda: self.emg.current() == (True, False)))
        self.assertTrue(self.wait_for(lambda: self.emg.current() == (False, False)))   # stale -> neutral

    def test_only_the_newest_message_counts(self):
        self.conn.sendall(b"EMG_STATE,1,80,0,15\nEMG_STATE,0,10,1,70\nEMG_STATE,1,70,1,80\n")
        self.assertTrue(self.wait_for(lambda: self.emg.current() == (True, True)))

    def test_garbage_and_split_messages_are_handled(self):
        self.conn.sendall(b"noise\nEMG_STATE,0,1")
        time.sleep(0.05)
        self.conn.sendall(b"0,1,60\nEMG_STATE,bad\n")
        self.assertTrue(self.wait_for(lambda: self.emg.current() == (False, True)))

    def test_cue_is_written_to_the_connection(self):
        self.assertTrue(self.wait_for(lambda: self.emg.connected))
        self.assertTrue(self.emg.send_cue(1, 0))
        self.assertEqual(self.conn.recv(64), b"CUE,1,0\n")

    def test_lost_connection_is_reported_and_player_goes_neutral(self):
        self.conn.sendall(b"EMG_STATE,1,80,0,15\n")
        self.assertTrue(self.wait_for(lambda: self.emg.current() == (True, False)))
        self.conn.close()
        self.assertTrue(self.wait_for(lambda: not self.emg.connected))
        self.assertTrue(self.wait_for(lambda: self.emg.current() == (False, False)))


class GameIntegrationTests(unittest.TestCase):
    def make_game(self):
        import game
        self.game_mod = game
        emg = SimulatedEmg()
        g = game.Game(emg=emg)
        return g, emg

    def test_actions_map_to_player_modes(self):
        g, _ = self.make_game()
        g.start_game()
        for action, mode in (("hop", "jump"), ("duck", "slide"), ("eat", "eat")):
            g.p.mode = "idle"
            g.do_action(action)
            self.assertEqual(g.p.mode, mode)

    def test_cue_sent_once_per_obstacle_with_matching_muscles(self):
        g, emg = self.make_game()
        g.start_game()
        for kind, expected in (("low", "CUE,1,0"), ("high", "CUE,0,1"), ("apple", "CUE,1,1")):
            g.obstacles = [self.game_mod.Obstacle(kind, 300, 100, 20, 20)]
            g.cued = None
            emg.cues_sent.clear()
            g.cue_next_obstacle()
            g.cue_next_obstacle()               # second call must not repeat the cue
            self.assertEqual(emg.cues_sent, [expected])

    def test_no_cue_while_the_player_is_mid_action(self):
        g, emg = self.make_game()
        g.start_game()
        g.obstacles = [self.game_mod.Obstacle("low", 300, 100, 20, 20)]
        g.p.mode = "jump"
        g.cue_next_obstacle()
        self.assertEqual(emg.cues_sent, [])
        g.p.mode = "idle"
        g.cue_next_obstacle()
        self.assertEqual(emg.cues_sent, ["CUE,1,0"])

    def test_simulated_key_flow_end_to_end(self):
        g, emg = self.make_game()
        emg.feed(True, False, now=0.0)
        self.assertEqual(emg.poll(now=0.0), [])          # waiting for the coincidence window
        emg.feed(True, False, now=0.2)
        self.assertEqual(emg.poll(now=0.2), ["hop"])


if __name__ == "__main__":
    unittest.main()
