# AmpuTrain Control Dashboard V3 — Sessions

This release upgrades V2 to a session-focused web UI. The device-facing serial protocol, physical Arduino firmware and virtual Arduino are unchanged.

## Run on Linux

Open two terminals in `bioe_dashboard_v3`:

```bash
python3 virtual_arduino.py
python3 dashboard.py --source virtual --no-browser
```

Open `http://127.0.0.1:8765` in your browser. For the real Uno, upload the included existing firmware and launch `python3 dashboard.py --source real --no-browser`, or switch to Real in the **New Session** page once its serial port is available.

Python standard library only. Stop the virtual Arduino before using the real source if desired.

## Pages

- **Dashboard**: high-level counts and episode response-rate chart; expandable read-only session history and two-episode comparison.
- **New Session**: the existing live EMG visualization, device controls, PWM pulses, downstream consumers, sampling-rate/threshold overrides, and record markers. Starting Live applies current form values, creates a new session folder and starts saving automatically.
- **Configuration**: saved defaults in `config/defaults.json`; new session forms load these defaults without enabling devices.

The left sidebar can collapse. `Stop Live` closes the active session and returns to the Dashboard.

## Episode validity

Each session holds **zero or one episode**. A valid episode requires exactly one successful explicit `RECORD_START` followed by a later `RECORD_STOP`. After `RECORD_STOP`, both marker controls are locked for that session. `Stop Live` does **not** fabricate a missing `RECORD_STOP`. All sessions, even incomplete ones, are saved. Data files of completed sessions are read-only through the UI; the application does not expose edit/delete endpoints.

Metrics and comparisons use only samples between valid markers. The raw data for incomplete sessions remains viewable in the session explorer.

## Basic response analysis (provisional)

- Groups back-to-back M1+M2 ON events as one paired cue when within **100 ms**; these are commanded activations, not verified simultaneous physical vibration.
- Detects **new** threshold OFF→ON transitions after each cue, within **2 seconds**.
- For one-channel cues, the other EMG must remain inactive during this window. For a paired cue, both must cross and be co-active in at least one state sample.
- Reports cue counts, misses, response rate, mean/median latency, and E1/E2 peak normalized amplitudes. These are exploratory software metrics, not validated clinical response measurements. ENV filtering, calibration changes, and lost messages affect interpretation.

The configuration snapshot is saved at the marker start; the session start configuration is separately preserved.

## Tests

```bash
python3 -m unittest -v test_dashboard test_history test_session_lifecycle
```

The Arduino Uno firmware has not been recompiled or tested against hardware as part of this UI release. **Human-connected electrode tests require the course electrical safety sign-off.**


## Downstream Integrations

AmpuTrain supports independent downstream systems such as Hapkit and a game. Both receive processed EMG activation data from the Python orchestrator.

### 1. Shared EMG Message Contract

All consumers receive newline-terminated messages in this format:

```text
EMG_STATE,<E1_ACTIVE>,<E1_AMPLITUDE>,<E2_ACTIVE>,<E2_AMPLITUDE>
```

Example:

```text
EMG_STATE,1,80,0,15
```

- **ACTIVE:** `1` when the sensor crosses its activation threshold; otherwise `0`.
- **AMPLITUDE:** Normalized EMG strength between 0 and 100, based on the sensor's calibrated range.

Amplitude can be nonzero even when the sensor is inactive.

The Arduino performs threshold detection and normalization. Python forwards the messages to connected consumers.

### 2. Hapkit Integration

**Communication:** USB serial to a separate Hapkit Arduino.

**Expected behavior:**

- E1 active only: Move Hapkit right, proportional to E1 amplitude.
- E2 active only: Move Hapkit left, proportional to E2 amplitude.
- Both active: Generate vibration instead of position control.
- Neither active: Enter a neutral or inactive state.
- Enforce motor limits and safely stop actuation if communication is lost.

| EMG state | Example Hapkit action |
|---|---|
| `1,80,0,15` | Move right to 80% of configured range |
| `0,10,1,70` | Move left to 70% of configured range |
| `1,70,1,80` | Vibrate |
| `0,10,0,15` | Neutral/inactive |

The Hapkit controller is responsible for its own movement and safety logic.

### 3. Game Integration

**Communication:** Virtual serial port using a Linux pseudo-terminal (PTY).

**Expected implementation:**

- Run as an independent process and expose a virtual serial port.
- Receive and parse `EMG_STATE` messages.
- Map E1-only, E2-only, both-active, and neither-active states to game actions.
- Use normalized amplitude for proportional game controls where appropriate.
- Process the latest available state rather than delayed, outdated messages.
- Return to a neutral state when communication stops.

The game developer decides how each EMG state maps to game actions. AmpuTrain only provides the normalized activation data.