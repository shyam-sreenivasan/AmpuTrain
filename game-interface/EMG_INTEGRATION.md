# AmpuTrain game: EMG integration handoff

## Where things stand
The game (branch `feature/emg-input`) can now be played with the two EMG channels. It reads the
orchestrator's `EMG_STATE` messages and sends buzzer cue requests back. It has been tested with a
fake orchestrator over TCP and with a keyboard simulator. It has **not** been tried with the real
orchestrator, a Linux PTY, or a real serial port.

## What the game does
| EMG state | Game action |
|---|---|
| E1 only | Hop (over a block) |
| E2 only | Duck (under a stalactite) |
| E1 + E2 | Eat the apple |
| Neither | Nothing |

- The game uses only the `ACTIVE` flags. Thresholds and normalization stay on the Arduino.
- Each contraction triggers **one** action. The player has to relax to neutral before the next one.
- When one muscle turns on, the game waits 120 ms for the other. If it joins, that is "eat". If
  not, it is a single hop or duck. This 120 ms window is a placeholder to tune with real signals.
- It uses only the newest message. If nothing arrives for 0.5 s, or the connection drops, the
  player counts as neutral and the game reconnects automatically.
- When a new obstacle needs a response, the game sends a cue line and shows the on-screen cue at
  the same moment: `CUE,1,0` (hop, E1 buzzer), `CUE,0,1` (duck, E2 buzzer), `CUE,1,1` (eat, both).
  There is no time limit; the cue stays up until the player acts.

## How to run it
```bash
pip install pygame
python game.py --emg /dev/pts/N        # orchestrator's pseudo-terminal (Linux)
python game.py --emg tcp://127.0.0.1:PORT   # or a TCP socket the orchestrator listens on
python game.py --emg-sim               # no hardware: hold 1 = E1, hold 2 = E2
python -m unittest -v test_emg_input   # tests
```
Details are in the header of `game.py` and in `emg_input.py`.

## What we need from you
1. **Give the game a connection.** Either print the PTY path (`/dev/pts/N`) when the orchestrator
   starts, or listen on a TCP port (the game connects as the client). Please try
   `python game.py --emg <your path>` and tell me what happens. The PTY path is the untested part.
2. **Keep sending `EMG_STATE`** as newline-terminated ASCII, continuously (at least about 10 per
   second, ideally every change plus a regular repeat). Silence for more than 0.5 s is treated
   as neutral.
3. **Handle the cue lines.** The game writes `CUE,<E1>,<E2>\n` to the same connection. Please read
   it and fire the matching buzzer(s) (1 = on). Decide the buzzer duration (the dashboard uses
   2 s) and log the time you receive each cue, since that is what response latency is measured
   from. This format is my proposal. If you want a different one, it is the single line
   `CUE_FORMAT` in `emg_input.py`. If you don't read cue lines, nothing breaks, but no buzzers fire.
4. **Check the 120 ms window** (`COINCIDENCE_WINDOW`) against real signals once electrodes can be
   used. The two muscles rarely start at exactly the same time.

## Questions to settle together
- The dashboard's response analysis expects a response within 2 s of a cue, but the game has no
  time limit. Should the analysis wait for the action however long it takes, or keep the 2 s cutoff?
- Who sends `RECORD_START` / `RECORD_STOP`: the dashboard, or should the game do it?
- What baud rate applies if we ever read the Arduino's serial port directly? (The game assumes
  115200.)

## Safety
No human-connected testing until the course electrical safety sign-off. Until then, use
`--emg-sim` or the virtual Arduino.
