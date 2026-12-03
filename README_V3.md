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
