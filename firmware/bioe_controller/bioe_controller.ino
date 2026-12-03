/*
 BIOE Controller / Arduino Uno (ATmega328P)
 Protocol V1: exactly matches bioe_serial_v3/virtual_arduino.py
 Serial 115200 8N1, newline-terminated ASCII.

 E1 A0 = MyoWare ENV; E2 A1 = MyoWare ENV
 M1 D5 = PWM control INPUT of an external motor driver
 M2 D6 = PWM control INPUT of an external motor driver

 SAFE POWER-ON: all PWM pins LOW; all devices software-disabled.
 Motor control inputs must be ACTIVE-HIGH, accept 5 V logic and ~980 Hz PWM.
 The motor itself must NEVER be powered directly by an Arduino GPIO.
 Bench tests only; no electrodes on people prior to safety approval.
*/
#include <Arduino.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

static const uint8_t EMG_PIN[2] = {A0, A1};
static const uint8_t MOTOR_PIN[2] = {5, 6};
static const char *const DEV_NAME[4] = {"E1", "E2", "M1", "M2"};
static const char *const PIN_NAME[4] = {"A0", "A1", "D5", "D6"};
static const uint8_t DEVICE_COUNT = 4;
static const unsigned long SERIAL_BAUD = 115200UL;

// A byte-ring buffer uses much less SRAM than seven fixed 176-byte slots.
// Reserve 256 bytes for command acknowledgments and related state events.
// The entire protocol line is queued atomically or not at all.
static const uint16_t TX_CAPACITY = 512;
static const uint16_t TX_CONTROL_RESERVE = 256;
static const uint8_t TX_LINE_SIZE = 176; // local formatting capacity; not a global queue array
static char txBytes[TX_CAPACITY];
static uint16_t txHead = 0, txUsed = 0;
static uint32_t droppedSamples = 0;

static const uint8_t RX_LINE_SIZE = 96;
static char rxLine[RX_LINE_SIZE];
static uint8_t rxLen = 0;
static bool rxOverflow = false;
static bool rxReady = false;

static bool enabled[4] = {false, false, false, false};
static uint8_t intensity[2] = {50, 50};  // percent; 0..100 saved, pulse requires >=1
static uint16_t durationMs[2] = {500, 500};
static uint8_t pwmNow[2] = {0, 0};
static bool pulseActive[2] = {false, false};
static uint32_t pulseStartUs[2] = {0, 0};
static uint32_t pulseDurationUs[2] = {0, 0};
static bool streaming = false;
static uint16_t sampleRateHz = 100;
static uint32_t nextSampleUs = 0;
static uint32_t emgSeq[2] = {0, 0};
// Per-channel calibration; changed only outside marked episodes.
static uint16_t emgMin[2] = {0, 0};
static uint16_t emgMax[2] = {1023, 1023};
static uint16_t emgThreshold[2] = {200, 200};
static uint16_t latestAdc[2] = {0, 0};
static bool episodeActive = false;
static uint32_t nextStateUs = 0;
static const uint32_t STATE_INTERVAL_US = 50000UL; // 20 Hz


// All event timestamps are device micros() (uint32 rollover is expected).
static uint16_t txFree() { return TX_CAPACITY - txUsed; }
static bool queueLine(const char *s, bool telemetry = false) {
  const size_t n = strlen(s);
  if (n >= TX_LINE_SIZE || n + 1 > txFree() ||
      (telemetry && txFree() - (n + 1) < TX_CONTROL_RESERVE)) {
    if (telemetry) ++droppedSamples;
    return false;
  }
  uint16_t tail = (txHead + txUsed) % TX_CAPACITY;
  for (size_t i = 0; i < n; ++i) {
    txBytes[tail] = s[i];
    tail = (tail + 1) % TX_CAPACITY;
  }
  txBytes[tail] = '\n';
  txUsed += (uint16_t)(n + 1);
  return true;
}

static void pumpSerialTx() {
  uint8_t budget = 48; // limit per-loop serial work
  while (txUsed && budget && Serial.availableForWrite() > 0) {
    Serial.write((uint8_t)txBytes[txHead]);
    txHead = (txHead + 1) % TX_CAPACITY;
    --txUsed;
    --budget;
  }
}

static void ackOK(const char *req, const char *payload = nullptr) {
  char buf[TX_LINE_SIZE];
  if (payload && payload[0]) snprintf(buf, sizeof(buf), "ACK,%s,OK,%s", req, payload);
  else snprintf(buf, sizeof(buf), "ACK,%s,OK", req);
  queueLine(buf);
}
static void ackErr(const char *req, const char *code) {
  char buf[TX_LINE_SIZE];
  snprintf(buf, sizeof(buf), "ACK,%s,ERR,%s", req, code);
  queueLine(buf);
}
static const char *stateName(uint8_t i) {return enabled[i] ? "ENABLED" : "DISABLED";}
static void emitState(uint8_t i) {
  char buf[64];
  snprintf(buf, sizeof(buf), "STATE,%lu,%s,%s",
           (unsigned long)micros(), DEV_NAME[i], stateName(i));
  queueLine(buf);
}
static void emitSession(const char *name) {
  char buf[48];
  snprintf(buf, sizeof(buf), "SESSION,%lu,%s", (unsigned long)micros(), name);
  queueLine(buf);
}
static void emitMotor(uint8_t m, uint8_t value, uint32_t t_us) {
  char buf[64];
  snprintf(buf, sizeof(buf), "MOTOR,%lu,M%u,%s,%u",
           (unsigned long)t_us, (unsigned)(m + 1), value ? "ON" : "OFF", value);
  queueLine(buf);
}
static void pwmWrite(uint8_t m, uint8_t value) {
  if (pwmNow[m] == value) return;
  analogWrite(MOTOR_PIN[m], value);
  uint32_t at = micros(); // timestamp immediately after applying PWM command
  pwmNow[m] = value;
  emitMotor(m, value, at);
}
static void stopMotor(uint8_t m) {
  pulseActive[m] = false;
  pwmWrite(m, 0);
}
static void serviceMotors() {
  const uint32_t now = micros();
  for (uint8_t m = 0; m < 2; ++m) {
    if (pulseActive[m] && (uint32_t)(now - pulseStartUs[m]) >= pulseDurationUs[m])
      stopMotor(m);
  }
}
static void serviceEMG() {
  if (!streaming) return;
  const uint32_t now = micros();
  if ((int32_t)(now - nextSampleUs) < 0) return;
  const uint32_t interval = 1000000UL / sampleRateHz;
  // Skip missed slots, rather than backdating measurements as if they existed.
  if ((uint32_t)(now - nextSampleUs) > interval) nextSampleUs = now + interval;
  else nextSampleUs += interval;

  for (uint8_t e = 0; e < 2; ++e) {
    if (!enabled[e]) continue;
    // Each analog channel is read and timestamped independently.
    const int adc = analogRead(EMG_PIN[e]);
    latestAdc[e] = (uint16_t)adc;
    const uint32_t t_us = micros();
    const uint32_t seq = ++emgSeq[e];
    char buf[64];
    snprintf(buf, sizeof(buf), "EMG,%lu,%lu,E%u,%d",
             (unsigned long)t_us, (unsigned long)seq, (unsigned)(e + 1), adc);
    queueLine(buf, true);
  }
  // One combined activation-state update for downstream consumers, 20 Hz.
  // Sample timestamps and normalized state share the Arduino clock.
  const uint32_t stateNow = micros();
  if ((int32_t)(stateNow - nextStateUs) >= 0) {
    nextStateUs = stateNow + STATE_INTERVAL_US;
    uint8_t active[2] = {0,0}, amp[2] = {0,0};
    for (uint8_t e = 0; e < 2; ++e) {
      if (!enabled[e]) continue;
      active[e] = latestAdc[e] >= emgThreshold[e] ? 1 : 0;
      int32_t normalized = ((int32_t)latestAdc[e] - emgMin[e]) * 100L / (emgMax[e] - emgMin[e]);
      if (normalized < 0) normalized = 0;
      if (normalized > 100) normalized = 100;
      amp[e] = (uint8_t)normalized;
    }
    char line[64];
    snprintf(line, sizeof(line), "EMG_STATE,%lu,%u,%u,%u,%u",
             (unsigned long)stateNow,active[0],amp[0],active[1],amp[1]);
    queueLine(line, true);
  }
}

// Return strict device index, or -1 on invalid device.
static int8_t deviceIndex(const char *s) {
  for (uint8_t i = 0; i < DEVICE_COUNT; ++i)
    if (strcmp(s, DEV_NAME[i]) == 0) return i;
  return -1;
}
static bool isDecimal(const char *s) {
  if (!s || !*s) return false;
  for (; *s; ++s) if (*s < '0' || *s > '9') return false;
  return true;
}
static bool parseNumber(const char *s, uint32_t *out) {
  if (!isDecimal(s)) return false;
  char *end = nullptr;
  unsigned long v = strtoul(s, &end, 10);
  if (!end || *end != '\0') return false;
  // Prevent extremely long decimal values silently wrapping.
  if (strlen(s) > 10) return false;
  *out = (uint32_t)v;
  return true;
}

// RX frame split in place. No dynamic String allocations.
static void dispatch(char *line) {
  char *parts[9];
  uint8_t n = 0;
  parts[n++] = line;
  for (char *p = line; *p; ++p) {
    if (*p == ',') {
      *p = '\0';
      if (n >= 9) { ackErr("0", "MALFORMED_COMMAND"); return; }
      parts[n++] = p + 1;
    }
  }
  const char *req = (n >= 2 && isDecimal(parts[1])) ? parts[1] : "0";
  if (n < 3 || strcmp(parts[0], "CMD") != 0 || !isDecimal(parts[1])) {
    ackErr(req, "MALFORMED_COMMAND"); return;
  }
  const char *op = parts[2];
  const uint8_t argc = n - 3;
  char **args = parts + 3;

  if (strcmp(op, "DISCOVER") == 0 && argc == 0) {
    char payload[160];
    snprintf(payload, sizeof(payload), "E1|A0|%s;E2|A1|%s;M1|D5|%s;M2|D6|%s",
             stateName(0), stateName(1), stateName(2), stateName(3));
    ackOK(req, payload); return;
  }
  if (strcmp(op, "STATUS") == 0 && argc == 0) {
    char payload[160];
    // Protocol v1 status fields must match the simulator exactly.
    snprintf(payload, sizeof(payload), "RATE=%u,STREAM=%s,E1=%s,E2=%s,M1=%s,M2=%s,M1_INT=%u,M1_DUR=%u,M1_PWM=%u,M2_INT=%u,M2_DUR=%u,M2_PWM=%u",
             sampleRateHz, streaming ? "ON" : "OFF",
             stateName(0), stateName(1), stateName(2), stateName(3),
             intensity[0], durationMs[0], pwmNow[0],
             intensity[1], durationMs[1], pwmNow[1]);
    ackOK(req, payload); return;
  }
  if (strcmp(op, "ENABLE") == 0 && argc == 1) {
    int8_t i = deviceIndex(args[0]);
    if (i < 0) { ackErr(req, "INVALID_DEVICE"); return; }
    enabled[i] = true;
    ackOK(req); emitState((uint8_t)i); return;
  }
  if (strcmp(op, "DISABLE") == 0) {
    bool selected[4] = {false, false, false, false};
    if (argc == 0) {
      for (uint8_t i = 0; i < 4; ++i) selected[i] = true;
    } else {
      for (uint8_t a = 0; a < argc; ++a) {
        int8_t i = deviceIndex(args[a]);
        if (i < 0 || selected[i]) { ackErr(req, "INVALID_DEVICE"); return; }
        selected[i] = true;
      }
    }
    for (uint8_t i = 0; i < 4; ++i) {
      if (!selected[i]) continue;
      if (i >= 2) stopMotor(i - 2);
      enabled[i] = false;
      emitState(i);
    }
    ackOK(req); return;
  }
  if (strcmp(op, "GET_EMG") == 0 && argc == 1) {
    int8_t dev = deviceIndex(args[0]);
    if (dev < 0 || dev > 1) { ackErr(req,"INVALID_DEVICE"); return; }
    char payload[40];
    snprintf(payload,sizeof(payload),"E%u,%u,%u,%u",(unsigned)(dev+1),emgMin[dev],emgMax[dev],emgThreshold[dev]);
    ackOK(req,payload);return;
  }
  if (strcmp(op, "SET_EMG") == 0 && argc == 3) {
    int8_t dev = deviceIndex(args[0]);
    if (dev < 0 || dev > 1) { ackErr(req,"INVALID_DEVICE"); return; }
    if (episodeActive) { ackErr(req,"EPISODE_ACTIVE"); return; }
    uint32_t v;
    if (!parseNumber(args[2],&v) || v>1023) {ackErr(req,"INVALID_ARGUMENT");return;}
    uint16_t mn=emgMin[dev],mx=emgMax[dev],th=emgThreshold[dev];
    if (strcmp(args[1],"MIN")==0) mn=(uint16_t)v;
    else if (strcmp(args[1],"MAX")==0) mx=(uint16_t)v;
    else if (strcmp(args[1],"THRESHOLD")==0) th=(uint16_t)v;
    else {ackErr(req,"INVALID_ARGUMENT");return;}
    if (!(mn<mx && th>=mn && th<=mx)) {ackErr(req,"INVALID_ARGUMENT");return;}
    emgMin[dev]=mn;emgMax[dev]=mx;emgThreshold[dev]=th;
    ackOK(req);
    char cfgLine[72];
    snprintf(cfgLine,sizeof(cfgLine),"CAL,%lu,E%u,%u,%u,%u",
             (unsigned long)micros(),(unsigned)(dev+1),mn,mx,th);
    queueLine(cfgLine);
    return;
  }
  if (strcmp(op, "SET_RATE") == 0 && argc == 1) {
    uint32_t rate = 0;
    if (!parseNumber(args[0], &rate) || rate < 10 || rate > 200) {ackErr(req, "INVALID_ARGUMENT");return;}
    sampleRateHz = (uint16_t)rate;
    nextSampleUs = micros();
    ackOK(req); return;
  }
  if (strcmp(op, "SET_MOTOR") == 0 && argc == 3) {
    int8_t d = deviceIndex(args[0]);
    if (d < 2) {ackErr(req, d == -1 ? "INVALID_DEVICE" : "INVALID_DEVICE");return;}
    uint8_t m = d - 2;
    uint32_t val = 0;
    if (!parseNumber(args[2], &val)) {ackErr(req,"INVALID_ARGUMENT");return;}
    if (strcmp(args[1], "INTENSITY") == 0 && val <= 100) intensity[m] = (uint8_t)val;
    else if (strcmp(args[1], "DURATION") == 0 && val >= 100 && val <= 2000) durationMs[m] = (uint16_t)val;
    else {ackErr(req,"INVALID_ARGUMENT");return;}
    ackOK(req); return;
  }
  if (strcmp(op, "PULSE") == 0 && (argc == 1 || argc == 3)) {
    int8_t d = deviceIndex(args[0]);
    if (d < 2) {ackErr(req,"INVALID_DEVICE");return;}
    uint8_t m = d - 2;
    if (!enabled[d]) {ackErr(req,"DEVICE_DISABLED");return;}
    if (pulseActive[m]) {ackErr(req,"DEVICE_BUSY");return;}
    uint32_t pct = intensity[m], dur = durationMs[m];
    if (argc == 3 && (!parseNumber(args[1], &pct) || !parseNumber(args[2], &dur))) {
      ackErr(req,"INVALID_ARGUMENT");return;
    }
    if (pct < 1 || pct > 100 || dur < 100 || dur > 2000) {ackErr(req,"INVALID_ARGUMENT");return;}
    uint8_t pwm = (uint8_t)((pct * 255UL + 50UL) / 100UL);
    pwmWrite(m, pwm);
    pulseStartUs[m] = micros();
    pulseDurationUs[m] = dur * 1000UL;
    pulseActive[m] = true;
    ackOK(req); return;
  }
  if (strcmp(op, "STREAM") == 0 && argc == 1) {
    if (strcmp(args[0], "START") == 0) {
      if (streaming) {ackErr(req,"INVALID_STATE");return;}
      streaming = true; episodeActive = false; nextSampleUs = micros();nextStateUs = nextSampleUs;
      ackOK(req); emitSession("START"); return;
    }
    if (strcmp(args[0], "STOP") == 0) {
      if (!streaming) {ackErr(req,"INVALID_STATE");return;}
      streaming = false;episodeActive = false;
      for (uint8_t m = 0; m < 2; ++m) stopMotor(m);
      emitSession("STOP"); ackOK(req); return;
    }
  }
  if (strcmp(op, "MARK") == 0 && argc == 1) {
    if (!streaming) {ackErr(req,"INVALID_STATE");return;}
    if (strcmp(args[0],"RECORD_START") != 0 && strcmp(args[0],"RECORD_STOP") != 0) {
      ackErr(req,"INVALID_ARGUMENT");return;
    }
    if (strcmp(args[0],"RECORD_START")==0) {
      if (episodeActive) {ackErr(req,"INVALID_STATE");return;}
      episodeActive=true;
    } else {
      if (!episodeActive) {ackErr(req,"INVALID_STATE");return;}
      episodeActive=false;
    }
    char buf[64];
    snprintf(buf, sizeof(buf), "MARK,%lu,%s", (unsigned long)micros(), args[0]);
    queueLine(buf); ackOK(req); return;
  }
  ackErr(req, "INVALID_COMMAND");
}
static void serviceRx() {
  // A command can emit up to five frames (DISABLE all: 4 STATE + ACK).
  // Wait for room before executing: never change the physical state without
  // having space to queue its correlated acknowledgment and state events.
  if (rxReady) {
    if (txFree() >= TX_CONTROL_RESERVE) {
      dispatch(rxLine);
      rxReady = false;
      rxLen = 0;
    } else return;
  }
  uint8_t budget = 48; // avoid starving acquisition during bursts
  while (budget-- && Serial.available() && !rxReady) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      if (rxOverflow) {
        strcpy(rxLine, "BAD");
      } else {
        rxLine[rxLen] = '\0';
      }
      rxOverflow = false;
      rxReady = true;
      // If TX has pending backlog, defer command processing to the next
      // loop iteration; motor expiration still runs normally.
    } else if (!rxOverflow) {
      if (rxLen < RX_LINE_SIZE - 1) rxLine[rxLen++] = c;
      else rxOverflow = true;
    }
  }
}

void setup() {
  // Force safe output before starting USB and parsing any commands.
  for (uint8_t m = 0; m < 2; ++m) {
    digitalWrite(MOTOR_PIN[m], LOW);
    pinMode(MOTOR_PIN[m], OUTPUT);
    analogWrite(MOTOR_PIN[m], 0);
  }
  pinMode(EMG_PIN[0], INPUT);
  pinMode(EMG_PIN[1], INPUT);
  Serial.begin(SERIAL_BAUD);
  char buf[48];
  snprintf(buf, sizeof(buf), "BOOT,1,%lu", (unsigned long)micros());
  queueLine(buf);
}
void loop() {
  serviceMotors();
  serviceEMG();
  serviceRx();
  pumpSerialTx();
  serviceMotors();
}
