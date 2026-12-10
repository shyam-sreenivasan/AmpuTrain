"""Flask-controlled virtual Arduino. Runs as a separate process, like virtual_arduino.py.

Requires `flask`, and the existing `virtual_arduino.py` and `protocol.py` in
this directory or on PYTHONPATH. Real serial protocol is unchanged.

Start: python3 virtual_arduino_flask.py
Browser: http://127.0.0.1:8766
AmpuTrain serial device: /tmp/bioe_virtual_arduino
"""
import argparse
import os
import pty
import signal
import threading
import time
import tty
from pathlib import Path

from flask import Flask, jsonify, render_template_string, request
from protocol import EMGS, MOTORS
from virtual_arduino import Device


class VirtualDevice(Device):
    """Arduino protocol + independently controlled, noisy EMG envelope signals."""

    def __init__(self, fd):
        super().__init__(fd)
        self.lock = threading.RLock()
        self.sim = {
            e: {"baseline": 100 if i == 0 else 160,
                "noise": 4, "contraction": 300, "pulse_ms": 1000,
                "held": False, "until": None}
            for i, e in enumerate(EMGS)
        }

    def dispatch(self, line):
        with self.lock:
            return super().dispatch(line)

    def tick(self):
        # The parent tick handles both physical-style motor timing and state
        # calculation. Override only the EMG ADC generator by shadowing its
        # tick method? Instead, keep the precise sampling/state code here.
        with self.lock:
            now = time.monotonic()
            for motor in MOTORS:
                deadline = self.motor_deadline[motor]
                if deadline is not None and now >= deadline:
                    self.stop_motor(motor)

            if self.streaming and now >= self.next_sample:
                step = 1 / self.rate
                self.next_sample = (now + step if now - self.next_sample > step
                                    else self.next_sample + step)
                for channel in EMGS:
                    if not self.enabled[channel]:
                        continue
                    s = self.sim[channel]
                    if s["until"] is not None and now >= s["until"]:
                        s["until"] = None
                    contracted = s["held"] or s["until"] is not None
                    adc = round(s["baseline"] +
                                (s["contraction"] if contracted else 0) +
                                self.rng.gauss(0, s["noise"]))
                    adc = max(0, min(1023, adc))
                    self.latest_adc[channel] = adc
                    self.seq[channel] = (self.seq[channel] + 1) & 0xFFFFFFFF
                    self.send(f"EMG,{self.micros()},{self.seq[channel]},{channel},{adc}")

            if self.streaming and now >= self.next_state:
                self.next_state = now + 1 / self.state_rate
                fields = []
                for channel in EMGS:
                    if not self.enabled[channel]:
                        fields.extend((0, 0))
                        continue
                    adc = self.latest_adc[channel]
                    cal = self.calibration[channel]
                    amplitude = max(0, min(100, round(
                        (adc - cal["min"]) * 100 / (cal["max"] - cal["min"]))))
                    fields.extend((int(adc >= cal["threshold"]), amplitude))
                self.send("EMG_STATE," + str(self.micros()) + "," +
                          ",".join(map(str, fields)))

    def update_sim(self, channel, params):
        if channel not in EMGS:
            raise ValueError("Unknown EMG channel")
        # Validate all fields before modifying anything.
        ranges = {
            "baseline": (10, 500), "noise": (0, 30),
            "contraction": (0, 900), "pulse_ms": (100, 5000)
        }
        changes = {}
        for name, value in params.items():
            if name not in ranges:
                raise ValueError("Unknown parameter: " + name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(name + " must be numeric")
            lo, hi = ranges[name]
            if not lo <= value <= hi:
                raise ValueError(f"{name} must be between {lo} and {hi}")
            changes[name] = int(value)
        with self.lock:
            self.sim[channel].update(changes)

    def activate(self, channel, action):
        if channel not in EMGS:
            raise ValueError("Unknown EMG channel")
        with self.lock:
            s = self.sim[channel]
            if action == "hold":
                s["held"], s["until"] = True, None
            elif action == "release":
                s["held"], s["until"] = False, None
            elif action == "pulse":
                s["held"] = False
                s["until"] = time.monotonic() + s["pulse_ms"] / 1000
            else:
                raise ValueError("Invalid action")

    def pulse_both(self):
        """Start E1 and E2 contractions together, using their own durations."""
        with self.lock:
            start = time.monotonic()
            for channel in EMGS:
                sensor = self.sim[channel]
                sensor["held"] = False
                sensor["until"] = start + sensor["pulse_ms"] / 1000

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            return {
                "streaming": self.streaming, "rate": self.rate,
                "sensors": {
                    e: {"enabled": self.enabled[e], "adc": self.latest_adc[e],
                        "threshold": self.calibration[e]["threshold"],
                        "min": self.calibration[e]["min"],
                        "max": self.calibration[e]["max"],
                        **{k: v for k, v in self.sim[e].items() if k != "until"},
                        "contracting": self.sim[e]["held"] or
                        (self.sim[e]["until"] is not None and now < self.sim[e]["until"])}
                    for e in EMGS
                },
                "motors": {
                    m: {"enabled": self.enabled[m], "on": self.pwm[m] > 0,
                        "pwm": self.pwm[m], "intensity": self.intensity[m],
                        "duration": self.duration[m]}
                    for m in MOTORS
                }
            }


HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>AmpuTrain | Virtual Hardware</title><style>
:root{color-scheme:dark;font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0}
*{box-sizing:border-box}body{margin:0 auto;max-width:1020px;padding:28px 20px}
h1{font-size:1.6rem;margin:0}p{color:#94a3b8;line-height:1.5}.top{display:flex;align-items:center;gap:16px;justify-content:space-between;flex-wrap:wrap}
.status{border:1px solid #334155;border-radius:20px;padding:10px 15px;font-size:.9rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:18px;margin-top:20px}
.card{background:#1e293b;border:1px solid #334155;border-radius:18px;padding:20px}
.card h2{font-size:1.1rem;margin:0 0 16px}.readout{font-size:2rem;font-variant-numeric:tabular-nums;font-weight:700}
label{display:flex;justify-content:space-between;gap:14px;margin-top:16px;font-size:.9rem}
input[type=range]{width:100%;accent-color:#38bdf8;margin:8px 0}button{border:0;border-radius:10px;padding:12px 14px;background:#0ea5e9;color:white;font-weight:650;cursor:pointer}
button.secondary{background:#475569}button:active{filter:brightness(1.3)}.actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:17px}
.dot{display:inline-block;width:12px;height:12px;border-radius:50%;background:#475569;margin-right:8px;vertical-align:middle}
.dot.on{background:#34d399;box-shadow:0 0 15px #34d399}.motor.on{background:#fb923c;box-shadow:0 0 20px #fb923c}
small{color:#94a3b8}.bad{color:#fca5a5}.notice{margin-top:18px;min-height:20px;color:#fbbf24}
</style></head><body>
<div class="top"><div><h1>AmpuTrain · Virtual Arduino</h1><p>Simulated hardware only · Arduino serial protocol unchanged</p></div><div class="status" id="stream">Stream: checking…</div></div>
<div class="grid" id="sensors"></div>
<div class="actions"><button id="both-pulse">Pulse BOTH (E1 + E2)</button></div>
<div class="grid"><section class="card"><h2>Virtual coin motors</h2><p>Game cues are routed through the orchestrator into Arduino PULSE commands. The motor indicators show the actual virtual PWM state.</p><div id="motors"></div></section><section class="card"><h2>How to test</h2><p>1. Connect the virtual Arduino in AmpuTrain.<br>2. Enable E1/E2 and M1/M2.<br>3. Start a session and click Start Live.<br>4. Adjust baselines or pulse contractions here.<br>5. Game cues should illuminate M1/M2 if cue routing is configured.</p><small>Rest values stream only when the orchestrator enables each channel and starts Live. No human hardware is connected.</small></section></div>
<div class="notice" id="notice"></div>
<script>
const names=['E1','E2'];
const fields=[['baseline','Rest baseline','ADC',10,500,1],['noise','Rest noise (σ)','ADC',0,30,1],['contraction','Contraction increase','ADC',0,900,10],['pulse_ms','Pulse duration','ms',100,5000,100]];
let ready=false;
function el(id){return document.getElementById(id)}
function note(t){el('notice').textContent=t}
async function post(url,body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const j=await r.json();if(!r.ok)throw Error(j.error||'Request failed');return j}
function makeCards(){
  for(const name of names){
    const card=document.createElement('section');card.className='card';card.innerHTML=`<h2><span class="dot" id="${name}-dot"></span>${name} · EMG sensor</h2><div class="readout"><span id="${name}-adc">—</span> <small>ADC</small></div><small id="${name}-details"></small><div id="${name}-fields"></div><div class="actions"><button id="${name}-pulse">Pulse</button><button id="${name}-hold" class="secondary">Hold contraction</button><button id="${name}-release" class="secondary">Release</button></div>`;
    el('sensors').appendChild(card);
    for(const [key,label,unit,min,max,step] of fields){
      const wrap=document.createElement('div');
      wrap.innerHTML=`<label for="${name}-${key}">${label}<strong id="${name}-${key}-value">—</strong></label><input id="${name}-${key}" type="range" min="${min}" max="${max}" step="${step}"/>`;
      el(`${name}-fields`).appendChild(wrap);
      const slider=el(`${name}-${key}`);
      slider.addEventListener('input',()=>el(`${name}-${key}-value`).textContent=slider.value+' '+unit);
      slider.addEventListener('change',()=>post(`/api/sensors/${name}`,{[key]:Number(slider.value)}).catch(e=>note(e.message)));
    }
    for(const action of ['pulse','hold','release'])el(`${name}-${action}`).onclick=()=>post(`/api/sensors/${name}/action`,{action}).catch(e=>note(e.message));
  }
}
async function refresh(){
 try{
  const r=await fetch('/api/status');if(!r.ok)throw Error('Status request failed');const d=await r.json();
  el('stream').textContent=`Stream: ${d.streaming?'ON':'OFF'} · ${d.rate} Hz`;
  for(const name of names){
    const s=d.sensors[name];el(`${name}-adc`).textContent=s.adc;
    el(`${name}-details`).textContent=`${s.enabled?'ENABLED':'DISABLED'} · threshold ${s.threshold} ADC · ${s.contracting?'CONTRACTING':'REST'}`;
    el(`${name}-dot`).classList.toggle('on',s.contracting);
    for(const [key,,, , ,] of fields){const slider=el(`${name}-${key}`);if(document.activeElement!==slider){slider.value=s[key];el(`${name}-${key}-value`).textContent=s[key]+(key==='pulse_ms'?' ms':' ADC')}}
  }
  el('motors').innerHTML=Object.entries(d.motors).map(([m,v])=>`<p><span class="dot motor ${v.on?'on':''}"></span><strong>${m}</strong> · ${v.enabled?'enabled':'disabled'} · ${v.on?'ON':'OFF'} · PWM ${v.pwm}/255</p>`).join('');
 }catch(e){note('Connection to virtual hardware UI lost: '+e.message)}
}
makeCards();
el('both-pulse').onclick=()=>post('/api/sensors/BOTH/action',{action:'pulse'}).catch(e=>note(e.message));
refresh();setInterval(refresh,200);
</script></body></html>"""


def create_app(device):
    app = Flask(__name__)

    @app.get("/")
    def index():
        return render_template_string(HTML)

    @app.get("/api/status")
    def status():
        return jsonify(device.snapshot())

    @app.post("/api/sensors/<channel>")
    def configure(channel):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="Expected JSON object"), 400
        try:
            device.update_sim(channel, payload)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(ok=True)

    @app.post("/api/sensors/<channel>/action")
    def action(channel):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="Expected JSON object"), 400
        try:
            if channel == "BOTH" and payload.get("action") == "pulse":
                device.pulse_both()
            else:
                device.activate(channel, payload.get("action"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(ok=True)

    return app


def main():
    p = argparse.ArgumentParser(description="AmpuTrain virtual Arduino with Flask UI")
    p.add_argument("--port", default="/tmp/bioe_virtual_arduino", help="Virtual Arduino serial symlink")
    p.add_argument("--http-port", type=int, default=8766, help="Local Flask port")
    args = p.parse_args()

    master, slave = pty.openpty()
    tty.setraw(slave)
    target = os.ttyname(slave)
    link = Path(args.port)
    if link.is_symlink():
        link.unlink()  # Matches existing simulator behavior; stop any old simulator first.
    elif link.exists():
        raise SystemExit(f"Refusing to overwrite {link}")
    link.symlink_to(target)
    dev = VirtualDevice(master)

    def shutdown(*_):
        dev.running = False

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    app = create_app(dev)
    web_thread = threading.Thread(
        target=lambda: app.run(host="127.0.0.1", port=args.http_port,
                               threaded=True, use_reloader=False), daemon=True)
    web_thread.start()
    print(f"Virtual Arduino serial: {link} -> {target}", flush=True)
    print(f"Virtual hardware controls: http://127.0.0.1:{args.http_port}", flush=True)
    try:
        dev.loop()
    finally:
        with dev.lock:
            for motor in MOTORS:
                dev.stop_motor(motor)
        os.close(master)
        os.close(slave)
        if link.is_symlink() and os.readlink(link) == target:
            link.unlink()


if __name__ == "__main__":
    main()
