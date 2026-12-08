# AmpuTrain

Arduino-based EMG training hardware with a Python experiment orchestrator and web dashboard.

## Responsibilities

- **Arduino Uno firmware** (`firmware/bioe_controller/bioe_controller.ino`): E1 (A0) and E2 (A1) MyoWare **ENV** ADC acquisition, calibration and thresholding, `EMG` (100 Hz per enabled channel by default) and `EMG_STATE` (20 Hz) telemetry, M1 (D5) and M2 (D6) driver PWM pulses, device-clock timestamps and command ACKs. **No experiment/episode/session state.**
- **Virtual Arduino** (`virtual_arduino.py`): a separate process implementing the **same** hardware serial protocol on a Linux PTY.
- **Python orchestrator** (`orchestrator_core.py`): serial ACK matching, data capture, one session containing zero/one explicitly marked episode, timestamp estimation, CSV recording, state forwarding. Owns experiment state.
- **Dashboard** (`dashboard.py` + `dashboard.html`): browser UI and HTTP endpoints; only requests actions and displays orchestrator state.
- **Consumers** (`consumers.py`): optional independent Hapkit and Game serial endpoints. They receive only processed `EMG_STATE` values.
- **Analysis** (`session_history.py`, `episode_analysis.py`): read-only post-session metrics.

## Quick start (Ubuntu, Python 3.10+; standard library only)

Terminal 1 (virtual hardware):

```bash
python3 virtual_arduino.py
```

Optional Terminal 2 (virtual Game receiver):

```bash
python3 virtual_consumer.py --path /tmp/ampu_game
```

Terminal 3 (dashboard):

```bash
python3 dashboard.py --source virtual
```

Browse to http://127.0.0.1:8765 if not opened automatically.

**Nothing is connected or streaming automatically.** In the dashboard: choose **Virtual** under Device Source → **Connect selected source** → enable **E1 / E2** → optionally **Apply settings to Arduino** → **Start New Session** → **Start Live** → optionally **Record marker / End marker** → **Stop live**. Raw ADC samples should appear in the rolling graph after E1/E2 are enabled and Live starts. Start New Session alone does not start sampling. Change thresholds outside an active episode only.

For a physical Arduino, flash `firmware/bioe_controller/bioe_controller.ino` using **Arduino Uno / 115200 baud**, connect via USB, and launch with `python3 dashboard.py --source real`. The configured real port is `/dev/ttyACM0` by default; change `config/defaults.json` if necessary. Close Arduino Serial Monitor before connecting. A physical Uno may reset when serial opens, so the serial interface waits for bootloader startup. Do not flash an older firmware version with episode commands; host and firmware should be updated together.

**Bench-test only until electrical and course safety review is complete.** Motor pins control **external active-HIGH motor-driver inputs**, not bare motors. Power and ground wiring must follow the hardware design. Never power a motor directly from Uno GPIO. Keep electrodes off people during unapproved bench tests.

## Session workflow

1. **Connect:** status check (and stop a stale stream if the previous host crashed); hardware remains otherwise unchanged; no session.
2. **Configure:** apply sensor calibration/threshold and motor settings, enable individual channels.
3. **New Session:** Python creates `data/session_*` and records metadata, but stream remains OFF.
4. **Start Live:** Python sends `CMD,id,STREAM,START`. Only enabled sensors stream `EMG,t_us,seq,E1|E2,adc`; processed combined states stream at 20 Hz. Python records and plots samples and forwards `EMG_STATE` to connected consumers.
5. **Record marker / End marker:** Python writes `RECORD_START`/`RECORD_STOP` to `markers.csv`, with its best estimate of Arduino time (based on last received hardware timestamp and monotonic clock). **No MARK command goes to Arduino.** Exactly one ordered pair makes a valid episode; an unmatched start remains incomplete.
6. **Stop live:** Python sends `STREAM,STOP`, closes and saves the session. Stop does not fabricate a Record Stop marker. A session with no Live is allowed and is incomplete.
7. **History:** inspect immutable saved sessions, raw EMG and motor events, cue response metrics.

Timestamps on Arduino messages originate from `micros()` and may wrap; Python unwraps for CSV recording. Python-created episode markers use an approximate clock mapping that includes USB/host scheduling uncertainty. They are **not** equivalent to hardware-timestamped triggers. Use a dedicated hardware sync signal if millisecond-accurate alignment becomes a requirement.

## Hardware command contract

All lines are ASCII newline-delimited, 115200 baud:

```text
CMD,1,STATUS
ACK,1,OK,RATE=100,STREAM=OFF,...
CMD,2,ENABLE,E1
ACK,2,OK
CMD,3,SET_EMG,E1,THRESHOLD,200
ACK,3,OK
CMD,4,STREAM,START
ACK,4,OK
EMG,123456,1,E1,417
EMG_STATE,123500,1,41,0,0
CMD,5,PULSE,M1,50,500
MOTOR,130000,M1,ON,128
MOTOR,630000,M1,OFF,0
CMD,6,STREAM,STOP
ACK,6,OK
```

Additional commands: `DISCOVER`, `DISABLE[,E1,E2,M1,M2]`, `GET_EMG,E1|E2`, `SET_RATE,hz`, `SET_EMG,channel,MIN|MAX|THRESHOLD,value`, `SET_MOTOR,motor,INTENSITY|DURATION,value`, `PULSE,motor[,intensity,duration]`. Device replies with `ACK,id,ERR,code` for rejected commands. `MARK`, `RECORD_START`, `RECORD_STOP`, and `EPISODE_ACTIVE` are **not** firmware operations.

Amplitude is `clamp(100*(ADC-min)/(max-min),0,100)`; active means `ADC >= threshold`. An inactive channel can still have nonzero amplitude; a disabled channel reports 0/0. These readings are the raw ADC readings **of MyoWare's ENV output**, not the unfiltered high-frequency EMG waveform.

## Downstream integrations

### 1. Shared EMG message contract

Consumers receive only the newline-terminated, timestamp-free message:

```text
EMG_STATE,<E1_ACTIVE>,<E1_AMPLITUDE>,<E2_ACTIVE>,<E2_AMPLITUDE>
```

For example, `EMG_STATE,1,80,0,15`. ACTIVE is 0 or 1; AMPLITUDE is normalized to 0–100. Arduino calculates these; Python forwards them. Consumers do not need EMG calibration logic.

### 2. Hapkit integration

Connect over a separate USB serial port (example `/dev/ttyACM1`). E1-only activation maps to movement right proportional to E1 amplitude; E2-only maps to movement left proportional to E2 amplitude; both-active maps to vibration; neither-active maps to neutral. Hapkit must enforce its own force/motor limits and stop safely on signal loss. This is an initial behavior mapping, not validated force control.

### 3. Game integration

Run the game independently and expose a Linux virtual serial port (example `/tmp/ampu_game`). Parse the same `EMG_STATE`, map E1-only/E2-only/both/neither to the game's controls, use amplitude for proportional control where appropriate, discard stale states, and return to neutral on signal loss. AmpuTrain owns no game-specific control logic.

## Testing

```bash
python3 -m unittest -v test_dashboard test_session_lifecycle test_history test_architecture
# Host-side C++ firmware smoke test (not an AVR compilation)
g++ -std=c++17 -Ifirmware/tests firmware/tests/test_firmware.cpp -o /tmp/ampu_firmware_smoke
/tmp/ampu_firmware_smoke
```

The host-side firmware smoke test does **not** verify compilation against actual ATmega328P memory limits; compile and upload using Arduino IDE / arduino-cli before a physical-board run.

Data remains under `data/` (ignored by Git). Configuration defaults are in `config/defaults.json`.

### Game haptic cues

With the Game consumer connected and acquisition Live, the game can send
`CUE,1,0` to pulse M1, `CUE,0,1` to pulse M2, or `CUE,1,1` to request
both pulses in sequence. Each motor uses its configured intensity and
duration and must be enabled in the dashboard. Actual motor events are
recorded with the session.
