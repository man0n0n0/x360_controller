#!/usr/bin/env python3
"""Game recorder — capture a real play session for the ghost-player rig.

Someone plays a game with an ordinary USB controller plugged into the
host; this script records the screen to a video and every controller
movement to a sequence JSON of the same name, in the format of
FORMAT_JSON.md. The pair then opens as is in
../raspberrypi_control_ui/record.py ("load" the video or the .json) and
replays on the servo controller in sync with the picture, or plays on
the installation through show.py.

    python3 record_game.py                    # game_<date>.mp4 + .json, Ctrl+C to stop
    python3 record_game.py run1               # run1.mp4 + run1.json
    python3 record_game.py run1 --countdown 5 # start after 5 s instead of 20
    python3 record_game.py run1 --stop-button back   # stop from the pad
    python3 record_game.py run1 --width 0     # full resolution (default: 1920 wide at most)
    python3 record_game.py --source /dev/video0 run1 # HDMI capture card (Linux)
    py record_game.py --source "dshow:USB Video" run1 # capture card (Windows)
    python3 record_game.py --source none run1 # controller only, no video
    python3 record_game.py --test             # print what the pad sends
    python3 record_game.py --list             # list controllers / sources

Requires pygame or pygame-ce (`pip install pygame-ce`: it has wheels
for every recent Python, pygame stops at 3.13) and ffmpeg, either on the PATH or
from `pip install imageio-ffmpeg` (wf-recorder instead for a Wayland
desktop). On Windows, double-click Enregistrer_une_partie.bat instead:
it installs all of this and opens record_game_gui.pyw. Runs on Linux (Raspberry
Pi included) and Windows: the screen is grabbed with x11grab, wf-recorder
or gdigrab, a capture card through V4L2 or DirectShow.

DESIGN NOTES

The pad is read through SDL's GameController layer (pygame._sdl2), not
raw joystick indices: SDL ships a mapping for the Xbox 360 pad and most
others, so "A" is the bottom face button and LEFTY is the left stick
whatever the driver reports. A pad SDL does not know can be described
with the SDL_GAMECONTROLLERCONFIG environment variable.

What is recorded matches what the rig can play, and how record.py
captures live input:
  - sticks and triggers are coalesced every FLUSH_MS, deltas only;
  - face buttons and d-pad go out the moment they change. The rig has a
    single servo for A/B/X/Y and one for the d-pad, so each is one
    channel: the last button pressed wins, and releasing it falls back
    to one still held (same for d-pad directions; diagonals become the
    most recent direction);
  - LB/RB, sticks clicks, Back/Start/Guide have no servo and are ignored.

Sync with the video: ffmpeg reports the timestamp of the first captured
frame ("start:" of input #0), on the wall clock for x11grab and on
either clock for v4l2; gdigrab and dshow are told to stamp on the wall
clock (-use_wallclock_as_timestamps), their own clocks being unreliable. Controller events are stamped on the monotonic
clock, and both clocks are sampled together at launch, so the event
times are shifted to put t=0 exactly on the first frame of the file.
wf-recorder gives no such timestamp: there the launch time is used, and
--offset corrects what is left by hand.

The video is a fragmented MP4 (a fragment every 2 s, no index to write
at the end): it stays playable even if the recorder is killed, the
machine crashes or the disk fills up. Stopping still waits for ffmpeg to
exit by itself; it is terminated only after STOP_TIMEOUT. A file from an
older version, cut during its "+faststart" pass, can be recovered with
repair_mp4.py.

Nothing is lost when things go wrong:
  - the sequence is saved every 5 s while recording (written beside,
    then swapped in), on the video's time base: if this script is killed
    or the machine crashes, the video and the sequence both survive, in
    sync, short of the last seconds;
  - ffmpeg is tied to this script (Linux: it gets SIGINT, its clean stop,
    if the script dies; Windows: a job object ends it), so it never keeps
    recording alone until the disk is full;
  - Ctrl+C, closing the terminal (SIGHUP), Ctrl+Break, the window's stop
    or a pad button all stop cleanly; so does a disk about to be full
    (below 0.5 GB free; a recording needs 2.5 GB free to start). A
    recording that ended by itself exits with status 3, files kept.

The sequence is cut to the video: the state the pad was in when the
video started becomes the first frame at t=0, events after the end are
dropped, and a closing frame at the video's duration puts every channel
back to neutral, so a looped replay does not carry a held trigger into
the next pass.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

WINDOWS = os.name == "nt"
STOP_TIMEOUT = 300   # s a stopped recorder gets to close the file before it is terminated
MIN_FREE_START = 2.0   # GB free on the disk needed to start a recording
MIN_FREE_STOP = 0.5    # GB: below this a recording stops by itself, cleanly
CHECKPOINT = 5         # s between two saves of the sequence during a recording
STOPPED_EARLY = 3      # exit status: the recording ended by itself (recorder
                       # died, disk full); the video and the sequence are kept

if sys.platform.startswith("linux"):
    import ctypes
    try:
        _LIBC = ctypes.CDLL(None, use_errno=True)
    except OSError:
        _LIBC = None
    _SIGINT = int(signal.SIGINT)

    def _stop_with_parent():
        """preexec_fn: if this script dies (killed, crashed), the kernel
        sends ffmpeg SIGINT, its clean stop, instead of leaving it
        recording on its own until the disk is full."""
        if _LIBC is not None:
            _LIBC.prctl(1, _SIGINT)          # PR_SET_PDEATHSIG


def kill_with_this_process(proc):
    """Windows: put proc in a job killed when this script ends, so a
    recorder whose script was killed (the window's forced close) does not
    keep recording on its own until the disk is full. The fragmented MP4
    it leaves stays playable. Best effort: any failure leaves things as
    they were."""
    if not WINDOWS:
        return None
    try:
        import ctypes
        u32, u64, size = ctypes.c_uint32, ctypes.c_uint64, ctypes.c_size_t

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64), ("LimitFlags", u32),
                        ("MinimumWorkingSetSize", size), ("MaximumWorkingSetSize", size),
                        ("ActiveProcessLimit", u32), ("Affinity", size),
                        ("PriorityClass", u32), ("SchedulingClass", u32)]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", u64 * 6),
                        ("ProcessMemoryLimit", size), ("JobMemoryLimit", size),
                        ("PeakProcessMemoryUsed", size), ("PeakJobMemoryUsed", size)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = ctypes.c_void_p
        k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                ctypes.c_void_p, u32]
        k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000   # KILL_ON_JOB_CLOSE
        if (k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
                and k32.AssignProcessToJobObject(job, int(proc._handle))):
            return job            # kept open until this process ends
    except Exception:
        pass
    return None


class QuietStream:
    """stdout / stderr that never raise. When the window reading this
    output is gone (closed, or hit by the same Ctrl+C in its terminal), a
    print to the dead pipe would raise BrokenPipeError in the middle of
    the stop, before the video is finalised and the sequence saved."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text):
        try:
            return self._stream.write(text)
        except (OSError, ValueError):
            return len(text)

    def flush(self):
        try:
            self._stream.flush()
        except (OSError, ValueError):
            pass

    def __getattr__(self, name):
        return getattr(self._stream, name)


def free_gb(path):
    """Free space, in GB, on the disk that holds path."""
    try:
        return shutil.disk_usage(os.path.dirname(os.path.abspath(path)) or ".").free / 1e9
    except OSError:
        return None


def find_ffmpeg():
    """ffmpeg from the PATH, else the one bundled by pip's imageio-ffmpeg
    (how the Windows launcher provides it: nothing to install by hand)."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = find_ffmpeg()

# No window: the game keeps the screen and the focus. Background events
# must be allowed explicitly, or SDL drops pad input when unfocused.
os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")
if WINDOWS:
    # SDL reads Xbox pads on Windows through Raw Input by default, whose
    # messages are only pumped by the real Windows video driver: under the
    # "dummy" driver the pad is listed but never sends a single event. So
    # keep the Windows driver (no window is opened anyway, only set_mode
    # would), and read Xbox pads through XInput, which is polled and works
    # in the background.
    os.environ.setdefault("SDL_JOYSTICK_RAWINPUT", "0")
else:
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

# A redirected Windows console may not encode "●" or "…".
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

try:
    import pygame
    from pygame._sdl2 import controller as sdlpad
except ImportError:
    sys.exit("pygame is required:  pip install pygame-ce")


FLUSH_MS = 30            # analogue coalescing, same as record.py
DEADZONE = 0.12          # real sticks rest slightly off centre
TRIG_DEADZONE = 0.03

CHANNELS = ("joyL", "joyR", "trigL", "trigR", "button", "arrow")
NEUTRAL = {
    "joyL": [0.0, 0.0], "joyR": [0.0, 0.0],
    "trigL": 0.0, "trigR": 0.0,
    "button": None, "arrow": None,
}

FACE = {
    pygame.CONTROLLER_BUTTON_A: "A", pygame.CONTROLLER_BUTTON_B: "B",
    pygame.CONTROLLER_BUTTON_X: "X", pygame.CONTROLLER_BUTTON_Y: "Y",
}
DPAD = {
    pygame.CONTROLLER_BUTTON_DPAD_UP: "up", pygame.CONTROLLER_BUTTON_DPAD_DOWN: "down",
    pygame.CONTROLLER_BUTTON_DPAD_LEFT: "left", pygame.CONTROLLER_BUTTON_DPAD_RIGHT: "right",
}
STOP_BUTTONS = {
    "back": pygame.CONTROLLER_BUTTON_BACK, "start": pygame.CONTROLLER_BUTTON_START,
    "guide": pygame.CONTROLLER_BUTTON_GUIDE,
}
AXES = {
    pygame.CONTROLLER_AXIS_LEFTX: ("joyL", 0), pygame.CONTROLLER_AXIS_LEFTY: ("joyL", 1),
    pygame.CONTROLLER_AXIS_RIGHTX: ("joyR", 0), pygame.CONTROLLER_AXIS_RIGHTY: ("joyR", 1),
    pygame.CONTROLLER_AXIS_TRIGGERLEFT: ("trigL", None),
    pygame.CONTROLLER_AXIS_TRIGGERRIGHT: ("trigR", None),
}


# ---------------------------------------------------------------------
# Controller state -> sequence deltas
# ---------------------------------------------------------------------
def stick(x, y, dz):
    """Raw [-1, 1] pair -> clamped, dead-zoned, rounded [x, y].

    The dead zone is radial and rescaled, so the value leaves 0 smoothly
    at the edge of the zone instead of jumping to dz."""
    mag = (x * x + y * y) ** 0.5
    if mag <= dz:
        return [0.0, 0.0]
    scale = min((mag - dz) / (1.0 - dz), 1.0) / mag
    return [round(x * scale, 3), round(y * scale, 3)]


def trigger(v, dz):
    if v <= dz:
        return 0.0
    return round(min((v - dz) / (1.0 - dz), 1.0), 2)


class PadState:
    """Accumulates pad events and turns them into format deltas."""

    def __init__(self, deadzone=DEADZONE):
        self.dz = deadzone
        self.raw = {"joyL": [0.0, 0.0], "joyR": [0.0, 0.0], "trigL": 0.0, "trigR": 0.0}
        self.buttons = []         # held face buttons, oldest first
        self.arrows = []          # held d-pad directions, oldest first
        self.sent = dict(NEUTRAL)

    def axis(self, axis, value):
        if axis not in AXES:
            return
        name, i = AXES[axis]
        v = max(-1.0, min(value / 32767.0, 1.0))
        if i is None:
            self.raw[name] = v
        else:
            self.raw[name][i] = v

    def press(self, button, down):
        """Update a face button / d-pad arm; returns the discrete delta."""
        for table, held, key in ((FACE, self.buttons, "button"),
                                 (DPAD, self.arrows, "arrow")):
            if button in table:
                name = table[button]
                if name in held:
                    held.remove(name)
                if down:
                    held.append(name)
                return self._diff({key: held[-1] if held else None})
        return {}

    def analog(self):
        """Delta of the sticks and triggers since the last call."""
        return self._diff({
            "joyL": stick(*self.raw["joyL"], self.dz),
            "joyR": stick(*self.raw["joyR"], self.dz),
            "trigL": trigger(self.raw["trigL"], TRIG_DEADZONE),
            "trigR": trigger(self.raw["trigR"], TRIG_DEADZONE),
        })

    def release_all(self):
        """Pad unplugged: everything back to rest."""
        self.raw = {"joyL": [0.0, 0.0], "joyR": [0.0, 0.0], "trigL": 0.0, "trigR": 0.0}
        self.buttons, self.arrows = [], []
        return self._diff(dict(NEUTRAL))

    def _diff(self, values):
        delta = {k: v for k, v in values.items() if self.sent[k] != v}
        self.sent.update(delta)
        return delta


# Fallback for a pad SDL has no GameController mapping for: read it as a
# raw joystick, assuming the Xbox layout most USB pads copy. The axis
# order is the one of the platform's Xbox driver (XInput on Windows, xpad
# on Linux); triggers there rest at -1 and go to +1.
if WINDOWS:
    RAW_AXES = {0: ("joyL", 0), 1: ("joyL", 1), 2: ("joyR", 0), 3: ("joyR", 1),
                4: ("trigL", None), 5: ("trigR", None)}
else:
    RAW_AXES = {0: ("joyL", 0), 1: ("joyL", 1), 2: ("trigL", None),
                3: ("joyR", 0), 4: ("joyR", 1), 5: ("trigR", None)}
RAW_BUTTONS = {0: pygame.CONTROLLER_BUTTON_A, 1: pygame.CONTROLLER_BUTTON_B,
               2: pygame.CONTROLLER_BUTTON_X, 3: pygame.CONTROLLER_BUTTON_Y,
               6: pygame.CONTROLLER_BUTTON_BACK, 7: pygame.CONTROLLER_BUTTON_START}
RAW_HAT = {(0, 1): pygame.CONTROLLER_BUTTON_DPAD_UP, (0, -1): pygame.CONTROLLER_BUTTON_DPAD_DOWN,
           (-1, 0): pygame.CONTROLLER_BUTTON_DPAD_LEFT, (1, 0): pygame.CONTROLLER_BUTTON_DPAD_RIGHT}


class XInput:
    """Xbox pads read straight from Windows' XInput (the xusb22.sys driver),
    without SDL: polled with ctypes, so it needs no window, no message
    pump and no focus. Produces the same (kind, code, value) inputs as the
    SDL path; when both see the same pad the duplicates are harmless,
    since PadState only reports actual changes."""

    BUTTONS = {
        0x1000: pygame.CONTROLLER_BUTTON_A, 0x2000: pygame.CONTROLLER_BUTTON_B,
        0x4000: pygame.CONTROLLER_BUTTON_X, 0x8000: pygame.CONTROLLER_BUTTON_Y,
        0x0001: pygame.CONTROLLER_BUTTON_DPAD_UP, 0x0002: pygame.CONTROLLER_BUTTON_DPAD_DOWN,
        0x0004: pygame.CONTROLLER_BUTTON_DPAD_LEFT, 0x0008: pygame.CONTROLLER_BUTTON_DPAD_RIGHT,
        0x0020: pygame.CONTROLLER_BUTTON_BACK, 0x0010: pygame.CONTROLLER_BUTTON_START,
    }
    RESCAN = 1.0              # s; polling an empty slot is slow, so rarely

    def __init__(self, dll=None):
        import ctypes

        class Gamepad(ctypes.Structure):
            _fields_ = [("buttons", ctypes.c_ushort), ("lt", ctypes.c_ubyte),
                        ("rt", ctypes.c_ubyte), ("lx", ctypes.c_short),
                        ("ly", ctypes.c_short), ("rx", ctypes.c_short),
                        ("ry", ctypes.c_short)]

        class State(ctypes.Structure):
            _fields_ = [("packet", ctypes.c_ulong), ("pad", Gamepad)]

        self._ctypes, self._State = ctypes, State
        self.dll = dll
        if self.dll is None and WINDOWS:
            for name in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
                try:
                    self.dll = ctypes.WinDLL(name)
                    break
                except OSError:
                    pass
        self.last = {}            # slot -> last (buttons, lt, rt, lx, ly, rx, ry)
        self._next_scan = 0.0

    def __bool__(self):
        return self.dll is not None

    def poll(self):
        out = []
        now = time.monotonic()
        scan = now >= self._next_scan
        if scan:
            self._next_scan = now + self.RESCAN
        for slot in range(4):
            if slot not in self.last and not scan:
                continue
            st = self._State()
            if self.dll.XInputGetState(slot, self._ctypes.byref(st)) != 0:
                if self.last.pop(slot, None) is not None:
                    print("controller unplugged (XInput %d)" % slot, file=sys.stderr)
                    out.append(("unplug", slot, None))
                continue
            g = st.pad
            cur = (g.buttons, g.lt, g.rt, g.lx, g.ly, g.rx, g.ry)
            old = self.last.get(slot)
            if old is None:
                print("controller: Xbox pad on XInput %d" % slot, file=sys.stderr)
                old = (0, 0, 0, 0, 0, 0, 0)
            self.last[slot] = cur
            if cur == old:
                continue
            changed = cur[0] ^ old[0]
            for mask, code in self.BUTTONS.items():
                if changed & mask:
                    out.append(("button", code, bool(cur[0] & mask)))
            # XInput's Y axes point up; the sequence format's point down.
            out += [("axis", pygame.CONTROLLER_AXIS_LEFTX, g.lx),
                    ("axis", pygame.CONTROLLER_AXIS_LEFTY, min(-g.ly, 32767)),
                    ("axis", pygame.CONTROLLER_AXIS_RIGHTX, g.rx),
                    ("axis", pygame.CONTROLLER_AXIS_RIGHTY, min(-g.ry, 32767)),
                    ("axis", pygame.CONTROLLER_AXIS_TRIGGERLEFT, g.lt * 32767 // 255),
                    ("axis", pygame.CONTROLLER_AXIS_TRIGGERRIGHT, g.rt * 32767 // 255)]
        return out


class Pads:
    """Opens every game controller SDL sees, including ones plugged in later."""

    def __init__(self, index=None):
        pygame.init()
        sdlpad.init()
        self.index = index
        self.open = {}            # instance id -> Controller
        self.raw = {}             # instance id -> Joystick (no SDL mapping)
        self.hats = {}            # instance id -> last hat value
        self.xinput = XInput()    # Windows only; falsy elsewhere

    def scan(self):
        for i in range(pygame.joystick.get_count()):
            self._add(i)
        if self.xinput:
            self.xinput.poll()    # reports the Xbox pads already plugged in

    @property
    def any(self):
        return bool(self.open or self.raw or (self.xinput and self.xinput.last))

    def _add(self, i):
        if self.index is not None and i != self.index:
            return
        if not sdlpad.is_controller(i):
            joy = pygame.joystick.Joystick(i)
            jid = joy.get_instance_id()
            if jid not in self.raw:
                joy.init()
                self.raw[jid] = joy
                print("controller: %s (unknown to SDL, read with the standard Xbox "
                      "layout: %d axes, %d buttons, %d hats)"
                      % (joy.get_name(), joy.get_numaxes(), joy.get_numbuttons(),
                         joy.get_numhats()), file=sys.stderr)
            return
        # Pads already present are reported again by DEVICEADDED at start.
        jid = pygame.joystick.Joystick(i).get_instance_id()
        if jid not in self.open:
            self.open[jid] = sdlpad.Controller(i)
            print("controller: %s" % pygame.joystick.Joystick(i).get_name(), file=sys.stderr)

    def handle(self, ev):
        """Device add / remove; returns True if a pad was removed."""
        if ev.type in (pygame.CONTROLLERDEVICEADDED, pygame.JOYDEVICEADDED):
            self._add(ev.device_index)
        elif ev.type in (pygame.CONTROLLERDEVICEREMOVED, pygame.JOYDEVICEREMOVED):
            pad = self.open.pop(ev.instance_id, None) or self.raw.pop(ev.instance_id, None)
            if pad:
                print("controller unplugged", file=sys.stderr)
                return True
        return False

    def translate(self, ev):
        """Raw joystick event of an unmapped pad -> [(kind, code, value)],
        kind "axis" (GameController axis, value -32768..32767) or "button"
        (GameController button, value pressed). Empty for anything else,
        including the raw events SDL also sends for mapped pads."""
        jid = getattr(ev, "instance_id", None)
        if jid not in self.raw:
            return []
        if ev.type == pygame.JOYAXISMOTION and ev.axis in RAW_AXES:
            name, i = RAW_AXES[ev.axis]
            if i is None:         # trigger: -1..1 at rest..pulled -> 0..1
                v = int((ev.value + 1.0) / 2.0 * 32767)
                code = (pygame.CONTROLLER_AXIS_TRIGGERLEFT if name == "trigL"
                        else pygame.CONTROLLER_AXIS_TRIGGERRIGHT)
            else:
                v = int(ev.value * 32767)
                code = {("joyL", 0): pygame.CONTROLLER_AXIS_LEFTX,
                        ("joyL", 1): pygame.CONTROLLER_AXIS_LEFTY,
                        ("joyR", 0): pygame.CONTROLLER_AXIS_RIGHTX,
                        ("joyR", 1): pygame.CONTROLLER_AXIS_RIGHTY}[(name, i)]
            return [("axis", code, v)]
        if ev.type in (pygame.JOYBUTTONDOWN, pygame.JOYBUTTONUP) and ev.button in RAW_BUTTONS:
            return [("button", RAW_BUTTONS[ev.button], ev.type == pygame.JOYBUTTONDOWN)]
        if ev.type == pygame.JOYHATMOTION and ev.hat == 0:
            # A hat is one value: release the old direction, press the new.
            old = self.hats.get(jid, (0, 0))
            self.hats[jid] = ev.value
            out = []
            for hat, down in ((old, False), (ev.value, True)):
                for axis in ((hat[0], 0), (0, hat[1])):
                    if axis != (0, 0) and axis in RAW_HAT:
                        out.append(("button", RAW_HAT[axis], down))
            return out
        return []


def read_pad(pads, state, on_delta, should_stop, stop_button=None):
    """Event loop. on_delta(t_monotonic, delta) is called for every change."""
    def apply(inputs, now):
        """Feed inputs to the state; True when the stop button is pressed."""
        for kind, code, value in inputs:
            if kind == "axis":
                state.axis(code, value)
            elif kind == "unplug":
                on_delta(now, state.release_all())
            elif stop_button is not None and code == stop_button:
                if value:
                    return True
            else:
                on_delta(now, state.press(code, value))
        return False

    # XInput is polled, so wake often enough to time a quick tap.
    tick = 4 if pads.xinput else FLUSH_MS
    next_flush = time.monotonic() + FLUSH_MS / 1000
    while not should_stop():
        timeout = max(0, min(tick, int((next_flush - time.monotonic()) * 1000)))
        ev = pygame.event.wait(timeout) if timeout else pygame.event.poll()
        now = time.monotonic()
        if pads.xinput and apply(pads.xinput.poll(), now):
            return
        while ev.type != pygame.NOEVENT:
            if ev.type == pygame.CONTROLLERAXISMOTION:
                inputs = [("axis", ev.axis, ev.value)]
            elif ev.type in (pygame.CONTROLLERBUTTONDOWN, pygame.CONTROLLERBUTTONUP):
                inputs = [("button", ev.button, ev.type == pygame.CONTROLLERBUTTONDOWN)]
            elif ev.type == pygame.QUIT:
                return
            else:
                inputs = pads.translate(ev)
                if not inputs and pads.handle(ev):
                    on_delta(now, state.release_all())
            if apply(inputs, now):
                return
            ev = pygame.event.poll()
        if now >= next_flush:
            on_delta(now, state.analog())
            next_flush = now + FLUSH_MS / 1000


# ---------------------------------------------------------------------
# Screen capture
# ---------------------------------------------------------------------
def default_source():
    if WINDOWS:
        return "desktop"
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wf-recorder"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return None


class Screen:
    """Records the screen (or a capture card) to a file in the background."""

    def __init__(self, source, path, args):
        self.source, self.path, self.args = source, path, args
        self.proc = None
        self.log = tempfile.NamedTemporaryFile("w+", prefix="record_game_",
                                               suffix=".log", delete=False)
        self.launch_mono = self.launch_wall = None

    def _command(self):
        a = self.args
        # Shrink to --width, never enlarge: a 2560-wide screen at 41 Mbit/s
        # gives 14 GB for 45 min, more than needed to watch the game.
        vf = (["-vf", "scale='min(%d,iw)':-2" % a.width] if a.width else [])
        if self.source == "wayland":
            return ["wf-recorder", "-y", "-f", self.path, "-c", "libx264",
                    "-p", "preset=%s" % a.preset, "-p", "crf=%d" % a.crf,
                    "-r", str(a.fps)] + (
                    ["-a"] if a.audio else [])
        if self.source == "x11":
            src = ["-f", "x11grab", "-framerate", str(a.fps), "-draw_mouse", "0"]
            if a.size:
                src += ["-video_size", a.size]
            src += ["-i", os.environ.get("DISPLAY", ":0") + ".0"]
        elif self.source == "desktop":    # Windows screen
            src = ["-f", "gdigrab", "-use_wallclock_as_timestamps", "1",
                   "-framerate", str(a.fps), "-draw_mouse", "0"]
            if a.size:
                src += ["-video_size", a.size]
            src += ["-i", "desktop"]
        elif self.source.startswith("dshow:"):   # Windows capture card
            src = ["-f", "dshow", "-use_wallclock_as_timestamps", "1",
                   "-rtbufsize", "256M", "-framerate", str(a.fps)]
            if a.size:
                src += ["-video_size", a.size]
            if a.input_format:
                src += ["-vcodec", a.input_format]
            src += ["-i", "video=" + self.source[len("dshow:"):]]
        else:                     # a V4L2 device: HDMI capture card, webcam
            src = ["-f", "v4l2", "-framerate", str(a.fps)]
            if a.size:
                src += ["-video_size", a.size]
            if a.input_format:
                src += ["-input_format", a.input_format]
            src += ["-i", self.source]
        audio = []
        if a.audio:
            kind, _, dev = a.audio.partition(":")
            audio = ["-f", kind, "-i", dev or "default"]
            if kind == "dshow":   # Windows: dshow:<microphone / line-in name>
                audio = ["-f", "dshow", "-use_wallclock_as_timestamps", "1",
                         "-i", "audio=" + dev]
        enc = ["-c:v", a.encoder, "-pix_fmt", "yuv420p"]
        if a.encoder == "libx264":
            enc += ["-preset", a.preset, "-crf", str(a.crf)]
        # A keyframe every 2 s: a fragment then always starts with one, so
        # a recording cut short loses 2 s at most, and the player can jump
        # anywhere (full screen toggle, catching up) without decoding up to
        # 8 s of video first (x264's default is a keyframe every 250 frames).
        enc += ["-g", str(max(1, int(a.fps * 2)))]
        if a.audio:
            enc += ["-c:a", "aac", "-b:a", "128k"]
        # No -thread_queue_size: ffmpeg 7+ (the one imageio-ffmpeg ships)
        # rejects it as an input option for gdigrab.
        # Fragmented MP4: a fragment is written every 2 s, so the file is
        # playable at every moment and a recorder killed or crashed loses
        # 2 s at most. "+faststart" instead rewrote the whole file after
        # the stop (minutes for a long game) and a kill during that pass
        # left a video without its index.
        return ([FFMPEG or "ffmpeg", "-hide_banner", "-nostats", "-y"]
                + src + audio + vf + enc
                + ["-movflags", "+frag_keyframe+empty_moov+default_base_moof",
                   "-frag_duration", "2000000", self.path])

    def start(self):
        cmd = self._command()
        if not (shutil.which(cmd[0]) or os.path.isfile(cmd[0])):
            raise RuntimeError("%s not found: install it, or pip install imageio-ffmpeg"
                               % os.path.basename(cmd[0]))
        self.launch_wall, self.launch_mono = time.time(), time.monotonic()
        # Own session / process group: Ctrl+C reaches only this script,
        # which then stops the recorder cleanly so the file is finalised.
        # On Windows also no console of its own: closing such a window
        # would kill ffmpeg in the middle of the recording.
        group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
                  | subprocess.CREATE_NO_WINDOW} if WINDOWS
                 else {"start_new_session": True})
        if sys.platform.startswith("linux"):
            group["preexec_fn"] = _stop_with_parent
        env = None
        if WINDOWS and self.source == "desktop":
            # With display scaling (125 %, 150 %) Windows hands a program
            # that is not DPI aware a shrunken screen, and gdigrab films
            # only its top-left part. This compatibility flag makes ffmpeg
            # see the real pixels.
            env = dict(os.environ)
            env["__COMPAT_LAYER"] = (env.get("__COMPAT_LAYER", "") + " HighDpiAware").strip()
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=self.log, env=env, **group)
        self.job = kill_with_this_process(self.proc)
        # No wait here: the pad is read from now on, and a recorder that
        # exits at once (bad option, no device) is caught by the main loop.

    def launch_error(self):
        """The log of a recorder that exited, as an error message."""
        return "recorder exited:\n" + self._log_tail()

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        if not self.proc:
            return
        if self.proc.poll() is None:
            try:
                if self.source == "wayland":
                    self.proc.send_signal(signal.SIGINT)
                else:
                    self.proc.stdin.write(b"q")
                    self.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            # Never cut ffmpeg short: it is writing the last fragment and
            # the index. Only a recorder hung for minutes is terminated.
            start, shown = time.monotonic(), False
            while self.proc.poll() is None:
                waited = time.monotonic() - start
                if waited > STOP_TIMEOUT:
                    print("\n! recorder not responding after %d s: terminated"
                          % STOP_TIMEOUT, file=sys.stderr)
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait()
                    break
                if waited >= 2:
                    shown = True
                    print("\rfinalising video… %d s" % waited, end="",
                          file=sys.stderr, flush=True)
                try:
                    self.proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            if shown:
                print(file=sys.stderr)

    def start_mono(self):
        """Monotonic time of the first frame in the file, and how it was found."""
        self.log.flush()
        # ffmpeg writes UTF-8 (device names...): never let a stray byte in
        # the locale's code page crash the stop before the sequence is saved.
        with open(self.log.name, encoding="utf-8", errors="replace") as f:
            text = f.read()
        m = re.search(r"Input #0.*?start: (-?[\d.]+)", text, re.S)
        if m:
            ts = float(m.group(1))
            # Sampled together at launch, so both clocks map to each other.
            if abs(ts - self.launch_wall) < 60:
                return self.launch_mono + (ts - self.launch_wall), "wall clock"
            if abs(ts - self.launch_mono) < 60:
                return ts, "monotonic clock"
        return self.launch_mono, "launch time (approximate, use --offset)"

    def duration(self):
        if shutil.which("ffprobe"):
            out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                  "-of", "csv=p=0", self.path],
                                 capture_output=True, text=True).stdout.strip()
            try:
                return float(out)
            except ValueError:
                return None
        # No ffprobe (imageio-ffmpeg ships ffmpeg alone): read ffmpeg's banner.
        out = subprocess.run([FFMPEG or "ffmpeg", "-hide_banner", "-i", self.path],
                             capture_output=True, text=True, errors="replace").stderr
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out)
        if not m:
            return None
        h, mn, sec = m.groups()
        return int(h) * 3600 + int(mn) * 60 + float(sec)

    def _log_tail(self, n=15):
        self.log.flush()
        with open(self.log.name, encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-n:])

    def cleanup(self, keep=False):
        self.log.close()
        if keep:
            print("recorder log kept: %s" % self.log.name, file=sys.stderr)
        else:
            os.unlink(self.log.name)


# ---------------------------------------------------------------------
# Sequence building
# ---------------------------------------------------------------------
def build_frames(events, t0, end):
    """events: [(t_monotonic, delta)] -> format frames on [0, end]."""
    state = dict(NEUTRAL)
    frames, before = [], {}
    for mono, delta in events:
        t = round(mono - t0, 4)
        if t < 0:
            before.update(delta)  # happened before the first video frame
            state.update(delta)
            continue
        if end is not None and t >= end:
            break
        frames.append([t, delta])
        state.update(delta)
    first = {k: v for k, v in before.items() if v != NEUTRAL[k]}
    if first:
        frames.insert(0, [0.0, first])
    end = round(end if end is not None else (frames[-1][0] if frames else 0.0), 4)
    # Close on neutral, so a looped replay restarts from rest; even with
    # nothing to reset, the closing entry pins the loop to the video.
    reset = {k: NEUTRAL[k] for k, v in state.items() if v != NEUTRAL[k]}
    if frames or reset or end > 0:
        frames.append([end, reset])
    return frames


def save(path, frames, video, sync=None):
    data = {"version": 1, "channels": list(CHANNELS),
            "duration": frames[-1][0] if frames else 0.0, "frames": frames}
    if video:
        data["video"] = os.path.basename(video)
    if sync:
        # How t=0 was put on the first frame, and the length of the video
        # the times were cut to: show.py compares that length with the
        # file it plays, so a video cut, repaired or re-encoded since, which
        # no longer matches these times, is reported instead of replayed
        # out of step.
        data["sync"] = sync
    # Written beside, then swapped in: a crash or a full disk during the
    # write leaves the previous version whole, never half a file.
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # Windows: the file is open elsewhere for a moment (a preview
            # reading it). Retry rather than lose the sequence.
            if attempt == 19:
                raise
            time.sleep(0.25)


# ---------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------
def dshow_devices():
    """[(kind, name)] of the DirectShow devices ffmpeg sees (Windows)."""
    if not FFMPEG:
        return []
    out = subprocess.run([FFMPEG, "-hide_banner", "-list_devices", "true",
                          "-f", "dshow", "-i", "dummy"],
                         capture_output=True, text=True, errors="replace").stderr
    return [(kind, name) for name, kind in re.findall(r'"([^"]+)" \((video|audio)\)', out)]


def video_sources():
    """[(value for --source, label)] available on this machine."""
    out = []
    if WINDOWS:
        out.append(("desktop", "screen"))
        out += [("dshow:" + n, n) for k, n in dshow_devices() if k == "video"]
    else:
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wf-recorder"):
            out.append(("wayland", "screen (Wayland)"))
        if os.environ.get("DISPLAY"):
            out.append(("x11", "screen (X11)"))
        out += [("/dev/" + d, "/dev/" + d) for d in sorted(os.listdir("/dev"))
                if d.startswith("video")]
    return out + [("none", "no video")]


def audio_sources():
    """[(value for --audio, label)]; the first one means no sound."""
    out = [("", "no sound")]
    if WINDOWS:
        out += [("dshow:" + n, n) for k, n in dshow_devices() if k == "audio"]
    else:
        out.append(("pulse:default", "default (PulseAudio)"))
    return out


def stop_on_stdin(stopping):
    """Stop when "q" or end of file arrives on stdin: how the GUI, which
    cannot send Ctrl+C to a child on Windows, ends a recording."""
    import threading

    def watch():
        for line in sys.stdin:
            if line.strip() == "q":
                break
        stopping["flag"] = True
    threading.Thread(target=watch, daemon=True).start()


CANCELLED = 2                 # exit status when stopped during the countdown


def beep(long=False):
    """Audible tick for the countdown, so it can be followed from the game."""
    if WINDOWS:
        try:
            import winsound
            winsound.Beep(1320 if long else 880, 400 if long else 120)
        except Exception:
            pass
    elif sys.stderr and sys.stderr.isatty():
        print("\a", end="", file=sys.stderr, flush=True)


def countdown(seconds, pads, state, events, stopping, stop_button):
    """Wait before recording; False if stopped meanwhile.

    The pad is read the whole time and its changes kept in `events`: they
    fall before the first video frame, so build_frames folds them into the
    starting state, and a stick already held when recording begins is
    recorded as held. The stop button, Ctrl+C or the GUI cancel it."""
    end = time.monotonic() + seconds
    for n in range(seconds, 0, -1):
        print("\rstarting in %2d s  -  get into the game" % n, end="",
              file=sys.stderr, flush=True)
        if n <= 3:
            beep()
        second = min(end - (n - 1), end)
        read_pad(pads, state, lambda t, d: d and events.append((t, d)),
                 lambda: stopping["flag"] or time.monotonic() >= second, stop_button)
        if stopping["flag"] or time.monotonic() < second:
            return False          # Ctrl+C / GUI, or the stop button
    beep(long=True)
    print("\r" + " " * 40, end="", file=sys.stderr, flush=True)
    return True


def list_all():
    pads = Pads()
    n = pygame.joystick.get_count()
    print("controllers:")
    for i in range(n):
        ok = "game controller" if sdlpad.is_controller(i) else "NOT mapped by SDL"
        print("  %d  %s  (%s)" % (i, pygame.joystick.Joystick(i).get_name(), ok))
    if not n:
        print("  none found")
    print("sources:  default = %s" % (default_source() or "none available"))
    if WINDOWS:
        print("  desktop   the screen, via ffmpeg gdigrab")
        for kind, name in dshow_devices():
            print('  dshow:%s   (%s%s)' % (name, kind, ", use with --audio" if kind == "audio" else ""))
    else:
        print("  x11       desktop via ffmpeg x11grab" + ("" if os.environ.get("DISPLAY") else "  (no $DISPLAY)"))
        print("  wayland   desktop via wf-recorder" + ("" if shutil.which("wf-recorder") else "  (wf-recorder not installed)"))
        for dev in sorted(d for d in os.listdir("/dev") if d.startswith("video")):
            print("  /dev/%s" % dev)
    print("  none      controller only")
    del pads


def main():
    if sys.stdout is not None:
        sys.stdout = QuietStream(sys.stdout)
    if sys.stderr is not None:
        sys.stderr = QuietStream(sys.stderr)
    ap = argparse.ArgumentParser(description="Record the screen and a USB controller "
                                 "into a video + sequence JSON for record.py.")
    ap.add_argument("name", nargs="?", help="output name, without extension "
                    "(default game_<date>)")
    ap.add_argument("--source", help="x11, wayland, /dev/videoN (Linux); desktop, "
                    "dshow:<device name> (Windows); none. See --list")
    ap.add_argument("--controller", type=int, help="controller index (see --list)")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--size", help="capture size WxH (default: whole screen / device default)")
    ap.add_argument("--width", type=int, default=1920,
                    help="shrink the video to at most this width, never enlarge "
                    "(default 1920, 0: full resolution)")
    ap.add_argument("--crf", type=int, default=18,
                    help="x264 quality, lower is better: 18 is visually lossless, "
                    "23 is x264's default (default 18)")
    ap.add_argument("--preset", default="superfast",
                    help="x264 speed preset; slower ones compress better but may drop "
                    "frames on a Pi (default superfast)")
    ap.add_argument("--input-format", help="capture card format, e.g. mjpeg")
    ap.add_argument("--audio", help="also record sound: pulse:default, alsa:hw:1,0 (Linux), "
                    "dshow:<device name> (Windows)")
    ap.add_argument("--encoder", default="libx264", help="e.g. h264_v4l2m2m on a Pi 4")
    ap.add_argument("--deadzone", type=float, default=DEADZONE,
                    help="stick dead zone, 0..1 (default %.2f)" % DEADZONE)
    ap.add_argument("--offset", type=float, default=0.0,
                    help="shift the controller later (+) or earlier (-) in seconds")
    ap.add_argument("--duration", type=float, help="stop by itself after this many seconds")
    ap.add_argument("--countdown", type=int, default=20,
                    help="seconds to wait before recording, to get into the game "
                    "(default 20, 0 to start at once)")
    ap.add_argument("--stop-button", choices=sorted(STOP_BUTTONS),
                    help="stop the recording from the pad with this button")
    ap.add_argument("--test", action="store_true", help="print the deltas, record nothing")
    ap.add_argument("--list", action="store_true", help="list controllers and sources")
    ap.add_argument("--stdin-stop", action="store_true",
                    help="also stop when a line \"q\" (or end of file) arrives on stdin")
    a = ap.parse_args()

    if a.list:
        list_all()
        return

    pads = Pads(a.controller)
    pads.scan()
    if not pads.any:
        print("waiting for a controller…", file=sys.stderr)
    state = PadState(a.deadzone)
    stop_button = STOP_BUTTONS.get(a.stop_button)
    stopping = {"flag": False}
    if a.stdin_stop:
        stop_on_stdin(stopping)

    if a.test:
        t0 = time.monotonic()

        def show(t, delta):
            if delta:
                print("%7.3f  %s" % (t - t0, json.dumps(delta)), flush=True)
        try:
            read_pad(pads, state, show, lambda: stopping["flag"], stop_button)
        except KeyboardInterrupt:
            pass
        return

    name = a.name or time.strftime("game_%Y%m%d_%H%M%S")
    name = os.path.splitext(name)[0] if name.endswith((".json", ".mp4")) else name
    json_path = name + ".json"
    source = a.source or default_source()
    if source is None:
        sys.exit("no screen to record: pass --source /dev/videoN, or --source none")
    if (source not in ("x11", "wayland", "desktop", "none")
            and not source.startswith("dshow:") and not os.path.exists(source)):
        sys.exit("no such source: %s" % source)
    screen = None if source == "none" else Screen(source, name + ".mp4", a)

    events = []
    for sig in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
        # SIGHUP: the terminal the window was started from is closed.
        # SIGBREAK: Ctrl+Break on Windows. All stop cleanly, like Ctrl+C.
        if hasattr(signal, sig):
            signal.signal(getattr(signal, sig), lambda *_: stopping.update(flag=True))

    if screen:
        free = free_gb(screen.path)
        if free is not None and free < MIN_FREE_START + MIN_FREE_STOP:
            sys.exit("only %.1f GB free on the disk of %s: free some space first "
                     "(a game takes several GB)" % (free, os.path.abspath(screen.path)))
        if free is not None:
            print("free space: %.0f GB" % free, file=sys.stderr)

    if a.countdown > 0 and not countdown(a.countdown, pads, state, events,
                                         stopping, stop_button):
        print("\ncancelled before the start: nothing recorded", file=sys.stderr)
        sys.exit(CANCELLED)

    if screen:
        try:
            screen.start()
        except (RuntimeError, OSError) as e:
            screen.cleanup(keep=True)
            sys.exit(str(e))
    rec_start = time.monotonic()
    deadline = rec_start + a.duration if a.duration else None
    last_print = [0.0]
    why = {"early": None}         # why the recording ended by itself
    next_disk = [rec_start + 5]

    def record(t, delta):
        if delta:
            events.append((t, delta))
        if t - last_print[0] >= 1.0:
            last_print[0] = t
            print("\r● rec  %6.1f s  %5d events  %s" % (
                t - rec_start, len(events),
                "Ctrl+C to stop" if not stop_button else
                "%s or Ctrl+C to stop" % a.stop_button), end="", file=sys.stderr, flush=True)

    def should_stop():
        if stopping["flag"]:
            return True
        now = time.monotonic()
        if deadline and now >= deadline:
            return True
        if screen and not screen.alive():
            why["early"] = "recorder"
            return True
        if screen and now >= next_disk[0]:
            next_disk[0] = now + 5
            free = free_gb(screen.path)
            if free is not None and free < MIN_FREE_STOP:
                why["early"] = "disk"
                return True
        return False

    def sync_point():
        """(t0, how): the monotonic time of the first video frame, once
        ffmpeg has reported it; None before."""
        if not screen:
            return rec_start, "recording start"
        t0, how = screen.start_mono()
        if how.startswith("launch") and screen.source != "wayland":
            return None
        return t0, how

    # Checkpoints: the sequence is saved every CHECKPOINT seconds while
    # recording, on the same time base as the final one. If this script
    # is killed or the machine crashes, the video (fragmented MP4) and the
    # sequence both survive, in sync, up to the last few seconds.
    halt = threading.Event()

    def checkpoints():
        while not halt.wait(CHECKPOINT):
            point = sync_point()
            if point is None:
                continue
            t0 = point[0] - a.offset
            try:
                save(json_path, build_frames(list(events), t0, time.monotonic() - t0),
                     screen.path if screen else None,
                     {"clock": point[1].split(" (")[0], "offset": a.offset,
                      "provisional": True})
            except Exception:
                pass                  # the next checkpoint or the final save will do
    saver = threading.Thread(target=checkpoints, daemon=True)
    saver.start()

    failed = launch_failed = False
    try:
        read_pad(pads, state, record, should_stop, stop_button)
    finally:
        rec_stop = time.monotonic()
        halt.set()
        saver.join()
        print("\nstopping…", file=sys.stderr)
        if why["early"] == "recorder":
            print("! the recorder stopped by itself:\n" + screen._log_tail(),
                  file=sys.stderr)
            # Gone before its first frame: a launch failure (bad device,
            # option), nothing worth keeping.
            launch_failed = (rec_stop - rec_start < 5
                             and not (os.path.exists(screen.path) and screen.duration()))
        elif why["early"] == "disk":
            print("! the disk is almost full: recording stopped to keep the video "
                  "and the controls intact", file=sys.stderr)
        if launch_failed:
            message = screen.launch_error()
            screen.cleanup(keep=True)
            for f in (screen.path, json_path):
                if os.path.exists(f):
                    os.remove(f)
            sys.exit(message)
        if screen:
            screen.stop()
            t0, how = screen.start_mono()
            end = screen.duration()
            if end is None:
                failed = True
                print("! the video could not be read, sequence kept on the "
                      "recording time.\n  To try to recover it: python3 %s %s"
                      % (os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "repair_mp4.py"), screen.path), file=sys.stderr)
                end = rec_stop - t0
            screen.cleanup(keep=failed or why["early"] == "recorder")
        else:
            t0, how, end = rec_start, "recording start", rec_stop - rec_start
        t0 -= a.offset
        frames = build_frames(events, t0, end)
        sync = None
        if screen and not failed:
            sync = {"clock": how.split(" (")[0], "offset": a.offset,
                    "video_duration": round(end, 3)}
            # The video must span the time from its first frame to the
            # stop (ffmpeg duplicates frames rather than lose time when the
            # machine falls behind). Much shorter means frames were lost
            # with their timing: the controls would drift from the picture.
            # (Not for a recorder that died: its file just ends early.)
            captured = rec_stop - (t0 + a.offset)
            if why["early"] != "recorder" and end < captured - 2.0:
                sync["warning"] = "video %.1f s for %.1f s captured" % (end, captured)
                print("! SYNC: the video lasts %.1f s but %.1f s were captured: frames"
                      " were lost,\n  the controls may drift from the picture. Try a"
                      " lower --width or a faster --preset." % (end, captured),
                      file=sys.stderr)
        save(json_path, frames, screen.path if screen and not failed else None, sync)
        print("synced on the %s" % how, file=sys.stderr)
        if screen and not failed:
            print("video     %s  (%.1f s)" % (screen.path, end))
        print("sequence  %s  (%d frames)" % (json_path, len(frames)))
        print("replay:   %s, then load %s"
              % (os.path.join("..", "raspberrypi_control_ui", "record.py"),
                 screen.path if screen and not failed else json_path))
    if why["early"]:
        sys.exit(STOPPED_EARLY)

if __name__ == "__main__":
    main()
