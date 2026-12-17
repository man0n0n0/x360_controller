"""Ghost-player controller — ESP32-C3 / MicroPython, USB-serial revision
--------------------------------------------------------------------
Offline twin of main.py. The control layer below is identical, line for
line: same servo drivers, same pins, same angles, same calibration mode
on the BOOT button. Only the transport differs — there is no Wi-Fi AP,
no HTTP server, no WebSocket and no embedded browser UI. A master
program on a Linux host drives the rig over the native USB CDC port
instead (see software/raspberrypi_control_ui/record.py).

NO MOTOR DRIVER:
  The L298N vibration motors are gone from this build. GPIO5-8 are no
  longer driven, and GPIO8 is only the SuperMini's built-in LED again.
  The "motorA" / "motorB" keys are still accepted but ignored, so the
  host program needs no change.

WHY USB IS THE FASTER LINK, NOT THE SLOWER ONE:
  The Wi-Fi build spends most of its latency budget on radio, not on
  code — association, retries, and the AP's own beacon interval. Native
  USB CDC on the C3 has none of that: it is a 12 Mbit/s wired pipe with
  no contention, and a control frame is a few dozen bytes. The limiting
  factor becomes the 50 Hz servo refresh again, exactly as it should be.

  It also removes the single-core scheduler pressure described in
  main.py: no TCP stack, no socket accept loop, no per-connection
  buffers competing with the servo coroutines for the same core.

PROTOCOL — newline-delimited JSON, one object per line, both directions.
  Chosen over a packed binary format deliberately: at these rates the
  parsing cost is irrelevant, and being able to drive the rig by typing
  a line into a serial terminal is worth far more during bring-up than
  the bytes it saves.

  HOST -> DEVICE, every key optional, unknown keys ignored:
      {"joyL": [x, y]}      x, y in -1.0 .. 1.0
      {"joyR": [x, y]}
      {"trigL": f}          0.0 (released) .. 1.0 (fully pulled)
      {"trigR": f}
      {"button": "A"|"B"|"X"|"Y"|null}      null == released
      {"arrow": "left"|"up"|"right"|"down"|null}
      {"ping": 1}           -> device replies {"ev": "pong"}
      {"get": 1}            -> device replies with a full state dump
      {"stop": 1}           -> zero every output immediately
      {"hb": 1}             -> heartbeat, no reply (see failsafe below)

  DEVICE -> HOST:
      {"ev": "ready"}                  once, at startup
      {"ev": "calib", "on": true}      BOOT button toggled calibration
      {"ev": "pong"}
      {"ev": "state", ...}             full state dump, answer to "get"
      {"ev": "failsafe"}               link went quiet, outputs zeroed
      {"ev": "err", "msg": "..."}      unparseable line

FAILSAFE:
  A servo rig that keeps a trigger pulled because the host crashed is a
  physical problem, not a software one. If nothing arrives from the host
  for LINK_TIMEOUT_MS, every output is zeroed. The host is expected to
  send {"hb":1} a few times a second when it has nothing else to say —
  cheap insurance, since idle periods are otherwise indistinguishable
  from a dead master.

RUNNING IT:
  boot.py imports `main`, so this file does not start on its own. Either
  point boot.py at `main_offline` instead, or from the REPL:
      >>> import main_offline
  Ctrl-C still interrupts: the protocol is plain ASCII JSON and never
  contains a 0x03 byte, so there is no reason to disable the interrupt.

For the full pin rationale and the LEDC-versus-RMT explanation, see the
docstring of main.py.
"""

import sys
import select
import time
import asyncio
import ujson
from machine import Pin, PWM
from esp32 import RMT


# ---------------------------------------------------------------------
# Servo driver (machine.PWM wrapper — 50 Hz, pulse width in microseconds)
# ---------------------------------------------------------------------
class Servo:
    def __init__(self, pin, freq=50, min_us=500, max_us=2500, angle_range=180):
        self._pwm = PWM(Pin(pin), freq=freq)
        self._min_us = min_us
        self._max_us = max_us
        self._angle_range = angle_range

    def move(self, angle):
        angle = max(0, min(self._angle_range, angle))
        us = self._min_us + (self._max_us - self._min_us) * angle / self._angle_range
        self._pwm.duty_ns(int(us * 1000))

    def deinit(self):
        self._pwm.deinit()


# ---------------------------------------------------------------------
# RMT servo driver — see main.py for why the triggers cannot use LEDC.
# ---------------------------------------------------------------------
class RMTServo:
    def __init__(self, channel, pin, home=0, min_us=500, max_us=2500,
                 angle_range=180, period_us=20000):
        self._rmt = RMT(channel, pin=Pin(pin), clock_div=80)
        self._min_us = min_us
        self._max_us = max_us
        self._angle_range = angle_range
        self._period_us = period_us
        self._last_us = None
        self._rmt.loop(True)
        self.move(home)

    def move(self, angle):
        angle = max(0, min(self._angle_range, angle))
        us = int(self._min_us + (self._max_us - self._min_us) * angle / self._angle_range)
        if us == self._last_us:
            return
        self._last_us = us
        # Stop the running frame before loading the new one, then restart
        # the loop — the sequence verified on the hardware with
        # tools/rmt_debug.py.
        self._rmt.loop(False)
        self._rmt.loop(True)
        self._rmt.write_pulses((us, self._period_us - us), 1)

    def deinit(self):
        self._rmt.loop(False)
        self._rmt.deinit()


# ---------------------------------------------------------------------
# Hardware map
# ---------------------------------------------------------------------
# Servos are brought up one at a time, STARTUP_STAGGER_MS apart: eight
# arms jumping at once draw enough inrush current to trip the C3's
# brownout detector and reset the board, which then starts them all
# again — a boot loop that looks like the servos moving on their own.
STARTUP_STAGGER_MS = 150

colored = Servo(pin=21)
time.sleep_ms(STARTUP_STAGGER_MS)
arrow_servo = Servo(pin=20)
time.sleep_ms(STARTUP_STAGGER_MS)
servoxl = Servo(pin=0)
time.sleep_ms(STARTUP_STAGGER_MS)
servoyl = Servo(pin=1)
time.sleep_ms(STARTUP_STAGGER_MS)
servoxr = Servo(pin=2)
time.sleep_ms(STARTUP_STAGGER_MS)
servoyr = Servo(pin=3)
time.sleep_ms(STARTUP_STAGGER_MS)

# machine.bitstream (the neopixel timing generator) claims one RMT
# channel at startup, leaving only one of the C3's two TX channels free.
# Releasing it falls bitstream back to bit-banging, which costs nothing
# here since no addressable LEDs are driven.
RMT.bitstream_channel(None)

trigger_travel = 35  # degrees swept from released (0) to fully pulled (1.0)
trigger_l_rest = trigger_travel
trigger_r_rest = 180 - trigger_travel

# Homed straight to their rest angle, so trigger_task's first pass finds
# them already in place and does not move them a second time.
trigger_l = RMTServo(channel=0, pin=4, home=trigger_l_rest)
time.sleep_ms(STARTUP_STAGGER_MS)
trigger_r = RMTServo(channel=1, pin=10, home=trigger_r_rest)

status_pin = Pin(8, Pin.OUT)   # SuperMini built-in LED, active LOW


def status_led(on):
    status_pin.value(0 if on else 1)


status_led(False)

boot_button = Pin(9, Pin.IN, Pin.PULL_UP)

centerxl, centeryl = 90, 90
centerxr, centeryr = 90, 90
radius = 9      # max servo travel, in degrees, at full joystick deflection
S = 0.015       # internal control-loop interval, in seconds

buttons = {"A": 40, "B": 140, "Y": 90, "X": 180}
arrows = {"down": 40, "right": 140, "up": 90, "left": 180}

LINK_TIMEOUT_MS = 1500   # host silence after which outputs are zeroed
SERIAL_POLL = 0.005      # how often the RX task drains the USB buffer

# ---------------------------------------------------------------------
# Calibration mode — unchanged from main.py. A BOOT button press parks
# every servo here and holds it, so arms can be reseated without the
# control loops fighting the adjustment; a second press hands control
# back to the host.
# ---------------------------------------------------------------------
CALIBRATION = {
    "colored": 90,               # coloured-button servo, off every button
    "arrow": 90,                 # d-pad servo, off every one of the four directions
    "joyL_x": centerxl,          # sticks centred
    "joyL_y": centeryl,
    "joyR_x": centerxr,
    "joyR_y": centeryr,
    "trigL": trigger_l_rest + trigger_travel,   # triggers fully pulled
    "trigR": trigger_r_rest - trigger_travel,
}

SERVOS = {
    "colored": colored,
    "arrow": arrow_servo,
    "joyL_x": servoxl,
    "joyL_y": servoyl,
    "joyR_x": servoxr,
    "joyR_y": servoyr,
    "trigL": trigger_l,
    "trigR": trigger_r,
}

state = {
    "button": None,
    "arrow": None,
    "joyL": (0.0, 0.0),
    "joyR": (0.0, 0.0),
    "trigL": 0.0,
    "trigR": 0.0,
    "calibrating": False,
}


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


# ---------------------------------------------------------------------
# Serial transport
# ---------------------------------------------------------------------
def send(obj):
    # print() is the whole TX path: MicroPython routes stdout straight to
    # the USB CDC endpoint, and it appends the newline the protocol uses
    # as its frame delimiter.
    print(ujson.dumps(obj))


def zero_outputs():
    state["button"] = None
    state["arrow"] = None
    state["joyL"] = (0.0, 0.0)
    state["joyR"] = (0.0, 0.0)
    state["trigL"] = 0.0
    state["trigR"] = 0.0


def apply_message(msg):
    for k in ("button", "arrow"):
        if k in msg:
            state[k] = msg[k]
    for k in ("joyL", "joyR"):
        if k in msg:
            x, y = msg[k]
            state[k] = (clamp(float(x), -1, 1), clamp(float(y), -1, 1))
    for k in ("trigL", "trigR"):
        if k in msg:
            state[k] = clamp(float(msg[k]), 0.0, 1.0)

    if msg.get("stop"):
        zero_outputs()
    if msg.get("ping"):
        send({"ev": "pong"})
    if msg.get("get"):
        send({
            "ev": "state",
            "button": state["button"],
            "arrow": state["arrow"],
            "joyL": list(state["joyL"]),
            "joyR": list(state["joyR"]),
            "trigL": state["trigL"],
            "trigR": state["trigR"],
            "calibrating": state["calibrating"],
        })


async def serial_rx_task():
    # Reads stdin a character at a time behind a poll() with a zero
    # timeout, so the coroutine never blocks the scheduler waiting on a
    # host that has nothing to say. asyncio.StreamReader is deliberately
    # not used: its behaviour over USB CDC varies between ports, whereas
    # poll() on sys.stdin is consistent.
    poller = select.poll()
    poller.register(sys.stdin, select.POLLIN)
    buf = ""
    last_rx = time.ticks_ms()
    link_up = False

    send({"ev": "ready"})

    while True:
        # Bounded per-pass drain: a host that floods the port must not be
        # able to starve the servo coroutines of scheduler time.
        for _ in range(256):
            if not poller.poll(0):
                break
            c = sys.stdin.read(1)
            if not c:
                break
            if c == "\n":
                line, buf = buf.strip(), ""
                last_rx = time.ticks_ms()
                link_up = True
                if line:
                    try:
                        apply_message(ujson.loads(line))
                    except (ValueError, TypeError, KeyError) as e:
                        send({"ev": "err", "msg": str(e)})
            elif c != "\r" and len(buf) < 512:
                buf += c
            elif len(buf) >= 512:
                buf = ""          # oversized garbage, resynchronise

        # Failsafe. Only armed once the host has spoken at least once, so
        # a board powered up with no master simply sits idle rather than
        # announcing a lost link it never had.
        if link_up and time.ticks_diff(time.ticks_ms(), last_rx) > LINK_TIMEOUT_MS:
            zero_outputs()
            link_up = False
            send({"ev": "failsafe"})

        await asyncio.sleep(SERIAL_POLL)


# ---------------------------------------------------------------------
# Control coroutines — identical to main.py
# ---------------------------------------------------------------------
async def button_task():
    # Edge-triggered: the servo only moves when state["button"] changes.
    # Press -> exact target angle, release -> a single nudge away from
    # the button. Re-applying every cycle would make the release nudge
    # accumulate instead of happening once.
    prev = "__unset__"
    current_angle = 90
    while True:
        if state["calibrating"]:
            prev = "__unset__"
            current_angle = CALIBRATION["colored"]
            await asyncio.sleep(S)
            continue
        b = state["button"]
        if b != prev:
            if b in buttons:
                current_angle = buttons[b]
            else:
                current_angle = current_angle + 25 if current_angle < 90 else current_angle - 25
            colored.move(current_angle)
            prev = b
        await asyncio.sleep(S)


async def arrow_task():
    prev = "__unset__"
    current_angle = 65
    while True:
        if state["calibrating"]:
            prev = "__unset__"
            current_angle = CALIBRATION["arrow"]
            await asyncio.sleep(S)
            continue
        a = state["arrow"]
        if a != prev:
            if a in arrows:
                current_angle = arrows[a]
            else:
                # 25 deg lands midway between two of the four positions
                # (40 -> 65, 90 -> 65, 140 -> 115, 180 -> 155) so no
                # neighbouring direction is pressed on the way out.
                current_angle = current_angle + 25 if current_angle < 90 else current_angle - 25
            arrow_servo.move(current_angle)
            prev = a
        await asyncio.sleep(S)


async def joystick_l_task():
    while True:
        if state["calibrating"]:
            await asyncio.sleep(S)
            continue
        x, y = state["joyL"]
        # Y is negated on both sticks, and X on the right stick only, to
        # match how the servo arms are mounted against the target sticks.
        servoxl.move(clamp(centerxl + x * radius, 0, 180))
        servoyl.move(clamp(centeryl - y * radius, 0, 180))
        await asyncio.sleep(S)


async def joystick_r_task():
    while True:
        if state["calibrating"]:
            await asyncio.sleep(S)
            continue
        x, y = state["joyR"]
        servoxr.move(clamp(centerxr - x * radius, 0, 180))
        servoyr.move(clamp(centeryr - y * radius, 0, 180))
        await asyncio.sleep(S)


async def trigger_task():
    while True:
        if state["calibrating"]:
            await asyncio.sleep(S)
            continue
        trigger_l.move(trigger_l_rest + state["trigL"] * trigger_travel)
        trigger_r.move(trigger_r_rest - state["trigR"] * trigger_travel)
        await asyncio.sleep(S)


async def boot_button_task():
    # Toggles calibration mode, and re-asserts the table every cycle
    # while it is active: the control loops check the flag on their own
    # S interval, so one of them can still push a stale angle out just
    # after the mode changes. Continuously re-asserting wins that race.
    # Seeded with the live level, not "released": BOOT is often still held
    # from the reset that skipped boot.py, and that must not count as a
    # press that drops the rig into calibration on its own.
    prev = boot_button.value()     # active low, released == 1
    while True:
        v = boot_button.value()
        if prev == 1 and v == 0:                  # falling edge = press
            state["calibrating"] = not state["calibrating"]
            status_led(state["calibrating"])
            send({"ev": "calib", "on": state["calibrating"]})
            if state["calibrating"]:
                # Park one servo at a time — all eight at once is the
                # same brownout as at startup. The bounce delay is
                # covered by the stagger.
                for name, angle in CALIBRATION.items():
                    SERVOS[name].move(angle)
                    await asyncio.sleep_ms(STARTUP_STAGGER_MS)
            else:
                await asyncio.sleep(0.2)          # ride out contact bounce
            v = boot_button.value()
        prev = v

        if state["calibrating"]:
            for name, angle in CALIBRATION.items():
                SERVOS[name].move(angle)

        await asyncio.sleep(0.02)


async def main():
    await asyncio.gather(
        serial_rx_task(),
        button_task(),
        arrow_task(),
        joystick_l_task(),
        joystick_r_task(),
        trigger_task(),
        boot_button_task(),
    )

# RMT channels are not released by Ctrl-C or a soft reset; without this,
# re-importing either main file in the same session fails at RMT() with
# ESP_ERR_NOT_FOUND because both TX channels are still held.
try:
    asyncio.run(main())
finally:
    trigger_l.deinit()
    trigger_r.deinit()
