#!/usr/bin/env python3
"""Ghost-player master — Linux host for main_offline.py

Drives the ESP32-C3 controller rig over USB serial: a live Tk interface
with the same layout as the old browser UI, plus a recorder that
captures a session to disk and replays it with its original timing.

    python3 control_host.py                 # pick the port in the UI
    python3 control_host.py /dev/ttyACM0    # or name it up front

Requires pyserial (`pip install pyserial`); Tk comes with CPython.

DESIGN NOTES

Baud rate is meaningless here and is not configurable. The C3's port is
native USB CDC, not a UART behind a bridge chip — the line settings are
negotiated away and frames move at USB speed regardless of what number
is passed to pySerial.

Outgoing input is coalesced at FLUSH_MS rather than sent per event, for
the reason the WebSocket build did the same: a mouse drag fires far
faster than a servo can act, and the useful ceiling is the 50 Hz servo
refresh. One exception — button and arrow presses bypass the queue and
go out immediately, because a fast press-and-release landing inside a
single flush window would collapse to "released" and drop the press.

The recorder stores *deltas*, not full frames: each entry is the set of
keys that actually changed, with the timestamp it changed at. A session
where only the left stick moves records only left-stick keys, so a
sequence stays readable and hand-editable as JSON.

Playback runs on its own thread and writes to the port directly instead
of going through the queue, so replay timing is the recorded timing and
not the flush grid.

Transport, deliberately minimal:
  - play always loops; the play button turns into pause, and pause
    resumes from the same point (the state at that point is re-sent);
  - starting from the top is preceded by a 3 s countdown;
  - while a sequence plays, every live input is overdubbed into it: the
    delta is inserted at its position in the current pass, and the player
    snapshots the frames at the start of every pass, so what was just
    played in comes back on the next loop. Nothing is erased;
  - one file button: "load" while no sequence is in memory, "save" once
    one is (loaded or recorded). Save writes back to the loaded file. The
    ✕ button closes the sequence and brings "load" back;
  - rec only exists to create a sequence from scratch.

Video: "load" also accepts a video. Its sequence is the JSON file of the
same name next to it — opened if it exists, created on the spot
otherwise — and its length is pinned to the video's. The video (and its
sound, through ffplay) then plays on the same clock as the sequence, so
commands can be placed against the picture with the overdub above.
Needs ffmpeg (ffmpeg, ffprobe, ffplay) on the PATH.
"""

import bisect
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    sys.exit("pyserial is required:  pip install pyserial")


FLUSH_MS = 30        # outgoing coalescing interval (~33 Hz)
HEARTBEAT_MS = 400   # must stay well under the device's LINK_TIMEOUT_MS

# Controller drawing. Every position below is a pixel coordinate in the
# reference picture "Xbox Navigation.png" (next to this file), scaled by S
# and shifted by (OX, OY), so the layout on screen matches the real pad.
S = 0.8
OX, OY = 430, 160


def P(x, y):
    """Reference-image pixel -> canvas pixel."""
    return (x - OX) * S, (y - OY) * S


BG = "#141416"       # window
BODY = "#1d1d21"     # controller shell
WELL = "#101012"     # interactive zones
LINE = "#3a3a40"     # outlines, decorative parts
DIM = "#80808a"      # labels, status text
FG = "#e6e6ea"       # knobs, active elements
FONT = ("TkFixedFont", 9)
FACE = {"A": "#57b35b", "B": "#dc4e4b", "X": "#3d86f2", "Y": "#eebd22"}

VIDEO_EXT = (".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v")
VIDEO_W = 560        # width the video is shown at, pixels
VIDEO_FPS = 25       # decode rate; enough to place commands by eye

# Every controllable channel, in the order a sequence file lists them.
# motorA / motorB (vibration) are legacy: old files may still carry them,
# and they replay harmlessly since the firmware ignores those keys.
CHANNELS = ("joyL", "joyR", "trigL", "trigR", "button", "arrow")

NEUTRAL = {
    "joyL": [0.0, 0.0], "joyR": [0.0, 0.0],
    "trigL": 0.0, "trigR": 0.0,
    "button": None, "arrow": None,
}


# ---------------------------------------------------------------------
# Serial link
# ---------------------------------------------------------------------
class Link:
    """Line-delimited JSON over the CDC port, with a reader thread."""

    def __init__(self, on_event, on_status):
        self._ser = None
        self._lock = threading.Lock()
        self._rx = None
        self._stop = threading.Event()
        self.on_event = on_event      # called from the reader thread
        self.on_status = on_status

    @property
    def connected(self):
        return self._ser is not None and self._ser.is_open

    def open(self, port):
        self.close()
        # A short read timeout keeps the reader thread responsive to
        # _stop even when the device is silent.
        self._ser = serial.Serial(port, 115200, timeout=0.1)
        self._stop.clear()
        self._rx = threading.Thread(target=self._reader, daemon=True)
        self._rx.start()
        self.on_status("connected: %s" % port)
        self.send({"get": 1})

    def close(self):
        self._stop.set()
        if self._rx and self._rx.is_alive():
            self._rx.join(timeout=0.5)
        self._rx = None
        if self._ser:
            try:
                # Leave the rig safe rather than frozen mid-input.
                self._raw_write({"stop": 1})
                self._ser.close()
            except Exception:
                pass
        self._ser = None

    def _raw_write(self, obj):
        self._ser.write((json.dumps(obj) + "\n").encode())

    def send(self, obj):
        if not self.connected:
            return
        try:
            with self._lock:
                self._raw_write(obj)
        except Exception as e:
            self.on_status("write failed: %s" % e)
            self._ser = None

    def _reader(self):
        buf = b""
        while not self._stop.is_set():
            try:
                chunk = self._ser.read(256)
            except Exception:
                break
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    self.on_event(json.loads(line.decode(errors="replace")))
                except ValueError:
                    # The device also carries MicroPython tracebacks and
                    # REPL noise on this port; surface it rather than
                    # silently dropping something that may be an error.
                    self.on_event({"ev": "raw", "msg": line.decode(errors="replace")})


# ---------------------------------------------------------------------
# Recorder / player
# ---------------------------------------------------------------------
class Sequence:
    def __init__(self):
        self.frames = []          # [[t_seconds, {delta}], ...]
        self.video = None         # file name of the associated video, if any
        self._t0 = None

    @property
    def duration(self):
        return self.frames[-1][0] if self.frames else 0.0

    def start(self):
        self.frames = []
        self._t0 = time.monotonic()

    def capture(self, delta):
        if self._t0 is None or not delta:
            return
        self.frames.append([round(time.monotonic() - self._t0, 4), dict(delta)])

    def stop(self):
        # A closing empty delta pins the sequence length to the moment rec
        # was stopped, not to the last input: a loop then keeps the pause
        # the performer left at the end. Sent as-is, {} is a no-op.
        if self._t0 is not None and self.frames:
            self.frames.append([round(time.monotonic() - self._t0, 4), {}])
        self._t0 = None

    def dub(self, delta, t):
        """Insert a delta at time t of the current playback pass."""
        if not delta:
            return
        t = round(min(max(t, 0.0), self.duration), 4)
        # insort keeps frames sorted and places the new entry after any
        # existing one at the same time; a single C call, so the player
        # thread never sees a half-updated list.
        bisect.insort(self.frames, [t, dict(delta)], key=lambda f: f[0])

    def save(self, path):
        with open(path, "w") as f:
            data = {"version": 1, "channels": list(CHANNELS),
                    "duration": self.duration, "frames": self.frames}
            if self.video:
                data["video"] = self.video
            json.dump(data, f, indent=1)

    def load(self, path):
        with open(path) as f:
            data = json.load(f)
        self.frames = [[float(t), d] for t, d in data["frames"]]
        self.video = data.get("video")


# ---------------------------------------------------------------------
# Joystick pad widget
# ---------------------------------------------------------------------
class Stick:
    """Analogue stick drawn on the controller canvas: drag the knob,
    release snaps it back to the centre like the real spring."""

    def __init__(self, cv, x, y, label, on_change):
        self.cv, self.on_change = cv, on_change
        self.cx, self.cy = P(x, y)
        self.r = 92 * S
        self.kr = 40 * S
        tag = "stick_" + label
        cx, cy, r = self.cx, self.cy, self.r
        cv.create_oval(cx - r, cy - r, cx + r, cy + r, fill=WELL, outline=LINE,
                       width=2, tags=tag)
        self.knob = cv.create_oval(0, 0, 0, 0, fill=LINE, outline="", tags=tag)
        self.set(0.0, 0.0)
        # While the mouse button is held, Tk keeps the pressed item as the
        # "current" one, so motion keeps arriving here even off the stick.
        cv.tag_bind(tag, "<ButtonPress-1>", self._drag)
        cv.tag_bind(tag, "<B1-Motion>", self._drag)
        cv.tag_bind(tag, "<ButtonRelease-1>", self._release)

    def _drag(self, e):
        dx = (e.x - self.cx) / self.r
        dy = (e.y - self.cy) / self.r
        # Clamp to the unit circle, not the unit square: dragging into a
        # corner must not report a magnitude of 1.41 on the diagonal.
        mag = (dx * dx + dy * dy) ** 0.5
        if mag > 1.0:
            dx, dy = dx / mag, dy / mag
        self.set(dx, dy)
        self.on_change([round(dx, 3), round(dy, 3)])

    def _release(self, _e):
        self.set(0.0, 0.0)
        self.on_change([0.0, 0.0])

    def set(self, dx, dy):
        """Move the knob without firing the callback (used by playback)."""
        travel = self.r - self.kr - 3
        x, y, k = self.cx + dx * travel, self.cy + dy * travel, self.kr
        self.cv.coords(self.knob, x - k, y - k, x + k, y + k)
        self.cv.itemconfig(self.knob, fill=FG if (dx or dy) else LINE)


class Trigger:
    """Analogue trigger: a slot above the shoulder. Drag down to pull,
    release springs back to 0."""

    def __init__(self, cv, x, label, on_change):
        self.cv, self.on_change = cv, on_change
        cx, self.top = P(x, 175)
        self.h, w = P(x, 290)[1] - self.top, 22 * S
        self.x0, self.x1 = cx - w, cx + w
        tag = "trig_" + label
        cv.create_rectangle(self.x0, self.top, self.x1, self.top + self.h,
                            fill=WELL, outline=LINE, width=2, tags=tag)
        self.bar = cv.create_rectangle(0, 0, 0, 0, fill=FG, outline="", tags=tag)
        cv.create_text(cx, self.top - 8, text=label, fill=DIM, font=FONT)
        self.set(0.0)
        cv.tag_bind(tag, "<ButtonPress-1>", self._drag)
        cv.tag_bind(tag, "<B1-Motion>", self._drag)
        cv.tag_bind(tag, "<ButtonRelease-1>", self._release)

    def _drag(self, e):
        v = round(min(max((e.y - self.top) / self.h, 0.0), 1.0), 2)
        self.set(v)
        self.on_change(v)

    def _release(self, _e):
        self.set(0.0)
        self.on_change(0.0)

    def set(self, v):
        self.cv.coords(self.bar, self.x0 + 3, self.top + 3,
                       self.x1 - 3, self.top + 3 + v * (self.h - 6))
        self.cv.itemconfig(self.bar, state="normal" if v > 0 else "hidden")


class Key:
    """Momentary key (face button or d-pad arm): pressed while held."""

    def __init__(self, cv, items, color, on_press, on_release):
        self.cv, self.items, self.color = cv, items, color
        for i in items:
            cv.tag_bind(i, "<ButtonPress-1>", lambda e: (self.set(True), on_press()))
            cv.tag_bind(i, "<ButtonRelease-1>", lambda e: (self.set(False), on_release()))

    def set(self, on):
        self.cv.itemconfig(self.items[0], fill=self.color if on else WELL)
        for label in self.items[1:]:          # letter goes dark on the lit button
            self.cv.itemconfig(label, fill=WELL if on else self.color)


# ---------------------------------------------------------------------
# Video
# ---------------------------------------------------------------------
def ffprobe(path, *args):
    return subprocess.run(["ffprobe", "-v", "error"] + list(args) + [path],
                          capture_output=True, text=True).stdout.strip()


class Video:
    """A video shown in a Tk label, decoded by ffmpeg as raw frames and
    paced against the sequence clock. Frames that come out late are
    dropped rather than shown late, so the picture never drifts from the
    sequence. Sound, if ffplay is installed, is a separate process
    started at the same instant."""

    def __init__(self, app, label, path):
        self.app, self.label, self.path = app, label, path
        dims = ffprobe(path, "-select_streams", "v:0", "-show_entries",
                       "stream=width,height", "-of", "csv=p=0")
        if not dims:
            raise ValueError("no video stream in %s" % path)
        w, h = (int(v) for v in dims.split(",")[:2])
        self.w, self.h = VIDEO_W, int(VIDEO_W * h / w) // 2 * 2
        # Some WebM files carry no container duration: count frames then.
        dur = ffprobe(path, "-show_entries", "format=duration", "-of", "csv=p=0")
        if dur in ("", "N/A"):
            n = ffprobe(path, "-select_streams", "v:0", "-count_packets", "-show_entries",
                        "stream=nb_read_packets,r_frame_rate", "-of", "csv=p=0")
            rate, packets = n.split(",")
            num, _, den = rate.partition("/")
            dur = int(packets) * float(den or 1) / float(num)
        self.duration = round(float(dur), 4)
        self._header = b"P6 %d %d 255\n" % (self.w, self.h)
        self._size = self.w * self.h * 3
        self._stop = threading.Event()
        self._gen = 0                 # frames from an older run are ignored
        self._audio = None
        self._img = None

    def _cmd(self, t, extra):
        return (["ffmpeg", "-v", "error", "-ss", "%.3f" % t, "-i", self.path, "-an"]
                + extra + ["-vf", "fps=%d,scale=%d:%d" % (VIDEO_FPS, self.w, self.h),
                           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])

    def start(self, start, t0):
        """Play from `start` seconds; sequence time 0 is monotonic t0."""
        self.stop()
        threading.Thread(target=self._run, args=(start, t0, self._stop, self._gen),
                         daemon=True).start()
        if shutil.which("ffplay"):
            self._audio = subprocess.Popen(
                ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet",
                 "-ss", "%.3f" % start, self.path],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)

    def stop(self):
        self._stop.set()
        self._stop = threading.Event()
        self._gen += 1
        if self._audio:
            self._audio.kill()
            self._audio = None

    def _run(self, start, t0, stop, gen):
        proc = subprocess.Popen(self._cmd(start, []), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
        try:
            i = 0
            while not stop.is_set():
                data = proc.stdout.read(self._size)
                if len(data) < self._size:
                    break
                due = t0 + start + i / VIDEO_FPS - time.monotonic()
                i += 1
                if due > 0:
                    if stop.wait(due):
                        break
                elif due < -0.1:
                    continue          # running late: drop, don't lag
                self.app.after(0, self._show, self._header + data, gen)
        finally:
            proc.kill()
            proc.wait()

    def still(self, t):
        """Show the single frame at t (used when stopped or paused)."""
        r = subprocess.run(self._cmd(min(t, max(self.duration - 0.1, 0)),
                                     ["-frames:v", "1"]),
                           capture_output=True)
        if len(r.stdout) >= self._size:
            self._show(self._header + r.stdout[:self._size], self._gen)

    def _show(self, ppm, gen):
        if gen != self._gen:
            return
        self._img = tk.PhotoImage(data=ppm, format="PPM")
        self.label.config(image=self._img)


# ---------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self, port=None):
        super().__init__()
        self.title("ghost-player master")
        self.configure(bg=BG)

        self.link = Link(self._on_device_event, self._set_status)
        self.seq = Sequence()
        self.pending = {}
        self.recording = False
        self.playing = False
        self._play_stop = threading.Event()
        self._pass_t0 = 0.0           # start of the current playback pass
        self.head = 0.0               # playhead, kept across pause/resume
        self.path = None              # file the sequence was loaded from / saved to
        self.dirty = False            # unsaved changes (recording or overdub)
        self._countdown_id = None
        self._rewind = False          # STOP during playback: playhead back to 0
        self.video = None             # Video playing along with the sequence
        self._suppress = False        # guards widget->send feedback loops

        self._build_ui()
        self.after(FLUSH_MS, self._flush)
        self.after(HEARTBEAT_MS, self._heartbeat)
        self.after(100, self._clock)
        self.protocol("WM_DELETE_WINDOW", self._quit)

        if port:
            self.port_var.set(port)
            self._connect()

    # -- transport ----------------------------------------------------
    def queue(self, **kw):
        """Coalesce continuous input until the next flush."""
        if self._suppress:
            return
        self.pending.update(kw)

    def send_now(self, **kw):
        """Discrete input: bypass the queue so a fast press is not lost."""
        if self._suppress:
            return
        if self.recording or self.playing:
            self._capture(kw)
        self.link.send(kw)

    def _capture(self, delta):
        if self.playing:              # auto overdub
            self.seq.dub(delta, time.monotonic() - self._pass_t0)
            self.dirty = True
            self._update_seq_label()
        else:
            self.seq.capture(delta)

    def _flush(self):
        if self.pending:
            if self.recording or self.playing:
                self._capture(self.pending)
            self.link.send(self.pending)
            self.pending = {}
        self.after(FLUSH_MS, self._flush)

    def _heartbeat(self):
        # Keeps the device's failsafe from firing during idle periods,
        # which are otherwise indistinguishable from a dead master.
        if self.link.connected and not self.pending:
            self.link.send({"hb": 1})
        self.after(HEARTBEAT_MS, self._heartbeat)

    # -- UI -----------------------------------------------------------
    def _build_ui(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TButton", background=BODY, foreground=FG,
                        bordercolor=LINE, lightcolor=BODY, darkcolor=BODY,
                        focuscolor=BODY, font=FONT, padding=(8, 3))
        style.map("TButton", background=[("active", LINE), ("disabled", BG)],
                  foreground=[("disabled", LINE)])
        style.configure("TCombobox", fieldbackground=WELL, background=BODY,
                        foreground=FG, bordercolor=LINE, arrowcolor=DIM)

        pad = dict(padx=6, pady=4)

        # --- connection row
        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", **pad)
        self.port_var = tk.StringVar()
        ports = [p.device for p in list_ports.comports()] or ["/dev/ttyACM0"]
        self.port_var.set(ports[0])
        ttk.Combobox(top, textvariable=self.port_var, values=ports,
                     width=18).pack(side="left")
        ttk.Button(top, text="connect", command=self._connect).pack(side="left", padx=4)
        ttk.Button(top, text="disconnect", command=self._disconnect).pack(side="left")
        ttk.Button(top, text="STOP", command=self._panic).pack(side="left", padx=12)
        self.status = tk.Label(top, text="idle", bg=BG, fg=DIM,
                               font=FONT)
        self.status.pack(side="left", padx=8)

        # --- the controller
        body = tk.Frame(self, bg=BG)
        body.pack(**pad)
        cv = self.cv = tk.Canvas(body, width=P(1410, 0)[0], height=P(0, 790)[1],
                                 bg=BG, highlightthickness=0)
        cv.pack(side="left")
        # Packed only while a video is open.
        self.video_label = tk.Label(body, bg=BG, bd=0)
        self._draw_shell()
        self.trigL = Trigger(cv, 675, "LT", lambda v: self.queue(trigL=v))
        self.trigR = Trigger(cv, 1165, "RT", lambda v: self.queue(trigR=v))
        self.padL = Stick(cv, 648, 518, "L", lambda v: self.queue(joyL=v))
        self.padR = Stick(cv, 1043, 640, "R", lambda v: self.queue(joyR=v))

        self.keys = {}
        for name, (x, y) in (("Y", (1190, 437)), ("X", (1115, 500)),
                             ("B", (1260, 493)), ("A", (1183, 557))):
            cx, cy = P(x, y)
            r = 31 * S
            ring = cv.create_oval(cx - r, cy - r, cx + r, cy + r, fill=WELL,
                                  outline=FACE[name], width=2)
            txt = cv.create_text(cx, cy, text=name, fill=FACE[name],
                                 font=("TkFixedFont", 10, "bold"))
            self._key("button", name, [ring, txt], FACE[name])
        # D-pad: one arm per direction, inside its round well.
        cx, cy = P(783, 632)
        r, w, l = 92 * S, 24 * S, 72 * S
        cv.create_oval(cx - r, cy - r, cx + r, cy + r, fill=WELL, outline=LINE, width=2)
        for val, (x0, y0, x1, y1) in (
                ("up", (cx - w, cy - l, cx + w, cy - w)),
                ("down", (cx - w, cy + w, cx + w, cy + l)),
                ("left", (cx - l, cy - w, cx - w, cy + w)),
                ("right", (cx + w, cy - w, cx + l, cy + w))):
            arm = cv.create_rectangle(x0, y0, x1, y1, fill=WELL, outline=LINE, width=2)
            self._key("arrow", val, [arm], FG)

        # --- transport
        trans = tk.Frame(self, bg=BG)
        trans.pack(fill="x", **pad)
        self.play_btn = ttk.Button(trans, text="▶ play", command=self._toggle_play)
        self.play_btn.pack(side="left")
        self.rec_btn = ttk.Button(trans, text="● rec", command=self._toggle_record)
        self.rec_btn.pack(side="left", padx=4)
        self.file_btn = ttk.Button(trans, text="load", command=self._file_action)
        self.file_btn.pack(side="left", padx=4)
        self.close_btn = ttk.Button(trans, text="✕", width=3, command=self._close_seq)
        self.close_btn.pack(side="left")
        self.seq_label = tk.Label(trans, text="no sequence", bg=BG, fg=DIM,
                                  font=FONT)
        self.seq_label.pack(side="left", padx=10)
        self.count_label = tk.Label(trans, text="", bg=BG, fg=FG,
                                    font=("TkFixedFont", 20, "bold"))
        self.count_label.pack(side="right", padx=10)
        self._update_seq_label()

        # --- device log
        self.log = tk.Text(self, height=5, width=64, bg=WELL, fg=DIM,
                           font=FONT, highlightthickness=0, bd=0)
        self.log.pack(fill="both", expand=True, **pad)

    def _key(self, key, value, items, color):
        self.keys[(key, value)] = Key(
            self.cv, items, color,
            lambda: self.send_now(**{key: value}),
            lambda: self.send_now(**{key: None}))

    def _draw_shell(self):
        """Everything that is drawn but controls nothing: shell, bumpers,
        back / guide / start."""
        cv = self.cv
        # Bumpers LB / RB, behind the shoulders.
        for pts in (((568, 350), (585, 312), (715, 305), (728, 340)),
                    ((1112, 340), (1125, 305), (1255, 312), (1272, 350))):
            cv.create_polygon([c for pt in pts for c in P(*pt)], smooth=True,
                              fill=BODY, outline=LINE, width=2)
        # Shell, traced around the picture's silhouette.
        shell = [(530, 420), (570, 345), (640, 300), (720, 300), (790, 325),
                 (920, 330), (1050, 325), (1120, 300), (1200, 300), (1270, 345),
                 (1310, 420), (1345, 540), (1355, 650), (1335, 730), (1280, 768),
                 (1200, 768), (1130, 730), (1060, 700), (920, 690), (780, 700),
                 (710, 730), (640, 768), (560, 768), (505, 730), (483, 650),
                 (495, 540)]
        cv.create_polygon([c for pt in shell for c in P(*pt)], smooth=True,
                          fill=BODY, outline=LINE, width=2)
        # Back, Guide (with its four player LEDs), Start.
        for x, r, label in ((820, 20, "◁"), (918, 46, ""), (1017, 20, "▷")):
            cx, cy = P(x, 503)
            cv.create_oval(cx - r * S, cy - r * S, cx + r * S, cy + r * S,
                           outline=LINE, width=2)
            if label:
                cv.create_text(cx, cy, text=label, fill=LINE, font=FONT)
        cx, cy = P(918, 503)
        r = 62 * S
        for start in (15, 105, 195, 285):
            cv.create_arc(cx - r, cy - r, cx + r, cy + r, start=start, extent=60,
                          style="arc", outline=LINE, width=2)

    # -- actions ------------------------------------------------------
    def _connect(self):
        try:
            self.link.open(self.port_var.get())
        except Exception as e:
            messagebox.showerror("connect", str(e))
            self._set_status("not connected")

    def _disconnect(self):
        self.link.close()
        self._set_status("disconnected")

    def _panic(self):
        self._cancel_countdown()
        self._play_stop.set()
        self.head = 0.0               # STOP rewinds; pause does not
        self._rewind = self.playing   # the worker would store its playhead otherwise
        if not self.playing:
            self.play_btn.config(text="▶ play")
            if self.video:
                self.video.still(0.0)
        self.pending = {}
        self.link.send({"stop": 1})
        self._reflect(NEUTRAL)
        self._set_status("STOP sent")

    def _toggle_record(self):
        # Only to create a sequence from scratch: once one exists, playing
        # it and moving the controls overdubs instead.
        if self.seq.frames and not self.recording:
            return
        self.recording = not self.recording
        if self.recording:
            self.seq.start()
            self.rec_btn.config(text="■ stop")
            self._set_status("recording")
        else:
            self.seq.stop()
            self.rec_btn.config(text="● rec")
            self.path, self.dirty, self.head = None, bool(self.seq.frames), 0.0
            self._set_status("recorded %d frames" % len(self.seq.frames))
        self._update_seq_label()

    # -- play / pause -------------------------------------------------
    def _toggle_play(self):
        if self.playing or self._countdown_id:
            self._cancel_countdown()
            self._play_stop.set()     # pause: the worker stores the playhead
            return
        if self.recording:
            self._toggle_record()
        if not self.seq.frames:
            messagebox.showinfo("play", "nothing recorded or loaded")
            return
        self.play_btn.config(text="❚❚ pause")
        if self.head == 0.0:
            self._countdown(3)        # from the top: give the performer 3 s
        else:
            self._start_worker()

    def _clock(self):
        # Playhead readout, where the countdown is shown when not playing.
        if self.playing:
            t = min(time.monotonic() - self._pass_t0, self.seq.duration)
            self.count_label.config(text="%5.1f / %.1f s" % (t, self.seq.duration))
        elif not self._countdown_id and self.count_label["text"]:
            self.count_label.config(text="")
        self.after(100, self._clock)

    def _countdown(self, n):
        if n == 0:
            self._countdown_id = None
            self.count_label.config(text="")
            self._start_worker()
            return
        self.count_label.config(text=str(n))
        self._countdown_id = self.after(1000, self._countdown, n - 1)

    def _cancel_countdown(self):
        if self._countdown_id:
            self.after_cancel(self._countdown_id)
            self._countdown_id = None
            self.count_label.config(text="")
            self.play_btn.config(text="▶ play")

    def _start_worker(self):
        self._play_stop.clear()
        self.playing = True
        threading.Thread(target=self._play_worker, args=(self.head,), daemon=True).start()

    def _state_at(self, t):
        """Full controller state after every frame before t."""
        state = dict(NEUTRAL)
        for ft, delta in self.seq.frames:
            if ft >= t:
                break
            state.update(delta)
        return state

    def _play_worker(self, start):
        try:
            if start > 0:
                # Resuming mid-sequence: put the rig where the sequence
                # is at that point, since pause zeroed it.
                state = self._state_at(start)
                self.link.send(state)
                self.after(0, self._reflect, state)
            while True:
                t0 = self._pass_t0 = time.monotonic() - start
                if self.video:
                    self.video.start(start, t0)
                # Snapshot per pass: overdub inserts into seq.frames while
                # this loop runs, and shows up on the next pass.
                for t, delta in list(self.seq.frames):
                    if t < start:
                        continue
                    # Sleep against absolute elapsed time, not cumulative
                    # gaps: the latter drifts, and a long sequence would
                    # end up noticeably behind its recorded timing.
                    wait = t - (time.monotonic() - t0)
                    if wait > 0 and self._play_stop.wait(wait):
                        break
                    if self._play_stop.is_set():
                        break
                    self.link.send(delta)
                    self.after(0, self._reflect, delta)
                if self._play_stop.is_set():
                    if self.seq.duration > 0:
                        self.head = min(time.monotonic() - t0, self.seq.duration)
                    return
                start = 0.0
                if self.seq.duration <= 0:
                    return            # a zero-length loop would spin
        finally:
            if self.video:
                self.video.stop()
            self.link.send({"stop": 1})
            self.after(0, self._play_done)

    def _play_done(self):
        self.playing = False
        if self._rewind:
            self.head, self._rewind = 0.0, False
        self.play_btn.config(text="▶ play")
        self._reflect(NEUTRAL)
        if self.video:
            self.video.still(self.head)
        self._set_status("paused at %.1fs" % self.head if self.head else "stopped")

    def _reflect(self, delta):
        """Mirror device state onto the widgets during playback, without
        the widget callbacks queueing it straight back to the device."""
        self._suppress = True
        try:
            if "joyL" in delta:
                self.padL.set(*delta["joyL"])
            if "joyR" in delta:
                self.padR.set(*delta["joyR"])
            for key, trig in (("trigL", self.trigL), ("trigR", self.trigR)):
                if key in delta:
                    trig.set(delta[key])
            for key in ("button", "arrow"):
                if key in delta:
                    for (k, v), item in self.keys.items():
                        if k == key:
                            item.set(v == delta[key])
        finally:
            self._suppress = False

    # -- file ---------------------------------------------------------
    def _file_action(self):
        if self.seq.frames:
            self._save()
        else:
            self._load()

    def _save(self):
        path = self.path or filedialog.asksaveasfilename(
            defaultextension=".json", filetypes=[("sequence", "*.json")])
        if not path:
            return
        self.seq.save(path)
        self.path, self.dirty = path, False
        self._update_seq_label()
        self._set_status("saved %s" % path)

    def _load(self):
        path = filedialog.askopenfilename(filetypes=[
            ("sequence or video", " ".join("*" + e for e in (".json",) + VIDEO_EXT)),
            ("sequence", "*.json"), ("video", " ".join("*" + e for e in VIDEO_EXT))])
        if not path:
            return
        video = None
        try:
            if path.lower().endswith(VIDEO_EXT):
                # A video brings its own sequence: same name, .json.
                video, path = path, os.path.splitext(path)[0] + ".json"
                if os.path.exists(path):
                    self.seq.load(path)
                else:
                    self.seq.frames = []
            else:
                self.seq.load(path)
                if self.seq.video:
                    video = os.path.join(os.path.dirname(path), self.seq.video)
            self.path, self.dirty, self.head = path, False, 0.0
            if video:
                self._open_video(video)
        except Exception as e:
            self.seq.frames = []
            self.path = None
            messagebox.showerror("load", str(e))
            self._update_seq_label()
            return
        self._update_seq_label()
        self._set_status("loaded %s" % path)

    def _open_video(self, path):
        self.video = Video(self, self.video_label, path)
        self.video_label.pack(side="left", padx=(8, 0))
        self.video.still(0.0)
        self.seq.video = os.path.basename(path)
        # The loop lasts as long as the video: pin the end with an empty
        # delta if the sequence is shorter.
        pinned = self.seq.duration < self.video.duration
        if pinned:
            self.seq.frames.append([self.video.duration, {}])
        if not os.path.exists(self.path):
            self.seq.save(self.path)  # the associated sequence now exists
        elif pinned:
            self.dirty = True         # existing file lengthened: offer to save

    def _close_video(self):
        if self.video:
            self.video.stop()
            self.video = None
            self.video_label.config(image="")
            self.video_label.pack_forget()

    def _close_seq(self):
        if self.dirty and not messagebox.askyesno("close", "Unsaved changes. Close anyway?"):
            return
        self._panic()
        self._close_video()
        self.seq.frames = []
        self.seq.video = None
        self.path, self.dirty, self.head = None, False, 0.0
        self._update_seq_label()
        self._set_status("closed")

    def _update_seq_label(self):
        loaded = bool(self.seq.frames)
        self.file_btn.config(text="save" if loaded else "load")
        self.file_btn.state(["disabled"] if self.recording else ["!disabled"])
        self.close_btn.state(["!disabled"] if loaded else ["disabled"])
        self.rec_btn.state(["disabled"] if loaded and not self.recording else ["!disabled"])
        if not loaded:
            self.seq_label.config(text="recording…" if self.recording else "no sequence")
            return
        name = self.path.rsplit("/", 1)[-1] if self.path else "new"
        self.seq_label.config(text="%s%s  %d frames / %.1fs"
                              % (name, " *" if self.dirty else "",
                                 len(self.seq.frames), self.seq.duration))

    # -- device feedback ----------------------------------------------
    def _on_device_event(self, msg):
        # Called on the reader thread — hop to the Tk thread before
        # touching any widget.
        self.after(0, self._show_event, msg)

    def _show_event(self, msg):
        ev = msg.get("ev")
        if ev == "calib":
            self._set_status("CALIBRATION %s" % ("ON" if msg.get("on") else "OFF"))
        elif ev == "failsafe":
            self._set_status("device failsafe: link lost")
        self.log.insert("end", json.dumps(msg) + "\n")
        self.log.see("end")

    def _set_status(self, text):
        self.status.config(text=text)

    def _quit(self):
        if self.dirty and not messagebox.askyesno("quit", "Unsaved changes. Quit anyway?"):
            return
        self._play_stop.set()
        self._close_video()
        self.link.close()
        self.destroy()


if __name__ == "__main__":
    App(sys.argv[1] if len(sys.argv) > 1 else None).mainloop()
