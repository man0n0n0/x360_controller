#!/usr/bin/env python3
"""Ghost-player show — video with a synchronised controller sequence

Plays a recorded game (video + sequence JSON) and, on the same clock,
replays the controller movements on the rig over USB. Two uses:

  - preview, on Windows or Linux: a window, the recorded controller
    drawn over the picture to check the sync, looping, no rig needed.
    It is what the "Prévisualiser" button of record_game_gui.pyw opens;
  - show: full screen for the installation, the rig driven over USB.

    python3 show.py --preview                         # pick a recording in a dialog
    python3 show.py partie1.mp4 --preview             # partie1.json is found next to it
    py show.py partie1.mp4 --preview --port COM5      # preview + the rig moving (Windows)
    python3 show.py film.mp4 sequence.json /dev/ttyACM0   # installation, full screen
    py show.py film.mp4 sequence.json COM3            # Windows

Keys: F full screen on / off, D hides / shows the controller drawn on
screen, ESC leaves full screen in preview (else stops), Q or Ctrl+C stop.
--fullscreen starts the preview full screen.

Sequence files are the ones written by record_game.py and record.py,
same format, no conversion step.

REQUIREMENTS
    pip install pygame-ce (or pygame), plus pyserial to drive the rig.
    ffmpeg on the PATH, or `pip install imageio-ffmpeg`: the Windows
    launcher installs all of it. ffprobe is not needed.

WHY FFMPEG AND NOT A PYTHON VIDEO LIBRARY
    pygame cannot decode video on its own. The usual alternative,
    opencv-python, is a ~90 MB dependency whose only job here would be
    decoding a file, and it still cannot play the soundtrack. ffmpeg
    decodes anything and scales the picture to the screen for free — so
    it does the decoding and pygame does nothing but display finished
    frames.

HOW SYNC WORKS
    One monotonic clock is started the moment the first frame is shown.
    Both the video and the sequence are scheduled against it
    independently, rather than one being driven off the other. Neither
    can therefore drag the other out of time: if the machine is briefly
    too slow, video frames are dropped to catch up while the controller
    keeps its own schedule, and both land back in step.

SAFETY
    The rig is commanded to neutral when the show ends, when ESC is
    pressed, and if this program crashes. The firmware also runs its own
    failsafe: it zeroes every output if it hears nothing for 1.5 s, so a
    host that dies mid-show cannot leave a trigger held down. The
    heartbeat below exists to keep that failsafe quiet during the long
    still passages of a sequence.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

# ---------------------------------------------------------------------
# Settings — edit these for the installation, or pass them on the
# command line, which overrides them.
# ---------------------------------------------------------------------
VIDEO = "game_20261218_193515.mp4"        # video file to play
SEQUENCE = "game_20261218_193515.json"     # sequence recorded with record.py
# USB serial port of the controller; on Windows, see Device Manager.
PORT = "COM3" if os.name == "nt" else "/dev/ttyACM0"

FULLSCREEN = True           # False gives a window, useful while setting up
LOOP = False                # True restarts video and sequence together
MAX_FPS = 30                # cap the decoded frame rate; 0 = play at source rate
HEARTBEAT = 0.4             # seconds; must stay well under the 1.5 s failsafe
PREVIEW_SIZE = (1280, 720)  # window size in preview

# MAX_FPS matters on small machines. Frames cross from ffmpeg to pygame
# as raw RGB, so the pipe carries width x height x 3 bytes per frame:
# 1080p at 60 fps is roughly 370 MB/s, which a desktop absorbs and a
# Raspberry Pi does not. Halving the rate halves that traffic, and it
# also halves the number of blits Python has to perform. The scheduler
# below drops frames rather than running late, so a source rate the
# machine cannot sustain looks *worse* than a cap it can hold: capped
# playback is smooth, uncapped playback stutters. Set 0 to disable.

NEUTRAL = {"joyL": [0.0, 0.0], "joyR": [0.0, 0.0],
           "trigL": 0.0, "trigR": 0.0,
           "motorA": 0.0, "motorB": 0.0,
           "button": None, "arrow": None}

WINDOWS = os.name == "nt"
HERE = os.path.dirname(os.path.abspath(__file__))
# Children get no console window of their own (the preview may run
# under pythonw, where every ffmpeg call would flash one).
NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}


def find_ffmpeg():
    """ffmpeg from the PATH, else the one bundled by pip's imageio-ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        sys.exit("ffmpeg is required: install it, or pip install imageio-ffmpeg")


# ---------------------------------------------------------------------
# Controller link — newline-delimited JSON over USB serial.
#
# Deliberately a self-contained copy rather than an import from
# record.py: that module pulls in Tk, and this program is meant to
# run on an installation machine that may have nothing but pygame
# installed. Thirty lines of duplication buys one file with no desktop
# dependencies.
# ---------------------------------------------------------------------
class Link:
    def __init__(self, port):
        import serial
        # Baud rate is a formality: the C3's port is native USB CDC, not
        # a UART behind a bridge chip, so the line settings are
        # negotiated away and frames move at USB speed regardless.
        self._ser = serial.Serial(port, 115200, timeout=0.1)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        # The device talks back (status events, calibration notices). It
        # is all ignored here, but the buffer must still be drained: an
        # unread port eventually blocks the firmware's own writes.
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self):
        while not self._stop.is_set():
            try:
                self._ser.read(256)
            except Exception:
                return

    def send(self, obj):
        try:
            with self._lock:
                self._ser.write((json.dumps(obj) + "\n").encode())
        except Exception as e:
            print("serial write failed:", e, file=sys.stderr)

    def close(self):
        self.send({"stop": 1})             # leave the rig safe
        time.sleep(0.05)                   # let it reach the device
        self._stop.set()
        try:
            self._ser.close()
        except Exception:
            pass


class NoLink:
    """Stand-in when no rig is connected: the preview still plays."""

    def send(self, obj):
        pass

    def close(self):
        pass


def open_link(port, required):
    """(link, status, ok): the rig on `port`, or NoLink if there is no
    port or it cannot be opened and the rig is optional (preview). An
    installation run (required) stops instead. `status` is the line the
    preview overlay shows, ok None / True / False for none / on / failed."""
    if not port:
        return NoLink(), "manette robot : aucune", None
    try:
        return Link(port), "manette robot : %s" % port, True
    except ImportError:
        why = "pyserial is not installed (pip install pyserial)"
    except Exception as e:
        why = "cannot open %s: %s" % (port, e)
    if required:
        sys.exit(why)
    print("no controller rig: %s. Preview only." % why, file=sys.stderr)
    return NoLink(), "manette robot : %s indisponible" % port, False


# ---------------------------------------------------------------------
# Video
# ---------------------------------------------------------------------
def probe(ffmpeg, path):
    """Return (width, height, fps, has_audio), read from ffmpeg's own
    description of the file: no ffprobe, which imageio-ffmpeg lacks."""
    out = subprocess.run([ffmpeg, "-hide_banner", "-i", path], capture_output=True,
                         text=True, errors="replace", **NO_WINDOW).stderr
    video = re.search(r"Stream #.*?Video:.*", out)
    if not video:
        sys.exit("no video stream found in %s" % path)
    line = video.group(0)
    w, h = (int(v) for v in re.search(r"\b(\d{2,5})x(\d{2,5})\b", line).groups())
    rate = re.search(r"([\d.]+) (?:fps|tbr)", line)
    fps = float(rate.group(1)) if rate else 30.0
    has_audio = bool(re.search(r"Stream #.*?Audio:", out))
    return w, h, fps, has_audio


def video_duration(ffmpeg, path):
    """Length of the video in seconds, from ffmpeg's banner, or None."""
    out = subprocess.run([ffmpeg, "-hide_banner", "-i", path], capture_output=True,
                         text=True, errors="replace", **NO_WINDOW).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out)
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else None


def sync_warning(ffmpeg, video, sequence):
    """A line of text if the sequence was not made for this video file.

    record_game.py cuts the sequence to the video and writes the video's
    length in it ("sync": {"video_duration"}; older files: "duration", the
    closing entry at the end of the video). A file that no longer has that
    length was cut, repaired or re-encoded since: its frames no longer sit
    at the times the controls were recorded against."""
    with open(sequence) as f:
        data = json.load(f)
    sync = data.get("sync") or {}
    if sync.get("provisional"):
        # Saved by a checkpoint of a recording that was interrupted: same
        # time base as the video, only shorter by the last few seconds.
        return None
    expected = sync.get("video_duration")
    same_name = (os.path.splitext(os.path.basename(video))[0]
                 == os.path.splitext(os.path.basename(sequence))[0])
    if expected is None and (data.get("video") == os.path.basename(video)
                             or (not data.get("video") and same_name)):
        expected = data.get("duration")
    actual = video_duration(ffmpeg, video)
    if sync.get("warning"):
        return "sync: %s at recording time" % sync["warning"]
    if expected and actual and abs(actual - expected) > 1.0:
        return ("sync: video %.1f s, controls recorded for %.1f s"
                % (actual, expected))
    return None


def open_video(ffmpeg, path, width, height, fps, start=0.0):
    """Start ffmpeg decoding to raw RGB frames on stdout.

    The picture is scaled to the screen and letterboxed by ffmpeg, so
    every frame arrives exactly screen-sized and pygame can blit it
    straight to (0, 0) with no per-frame scaling work.

    `fps` is the rate frames actually leave ffmpeg at, already capped by
    MAX_FPS. The fps filter does the dropping inside ffmpeg, which is
    far cheaper than shipping frames down the pipe for Python to discard.

    `start` seeks first: used to carry on at the same instant after the
    window changes size (full screen on / off).
    """
    seek = ["-ss", "%.3f" % start] if start > 0 else []
    scale = ("scale=%d:%d:force_original_aspect_ratio=decrease,"
             "pad=%d:%d:(ow-iw)/2:(oh-ih)/2,fps=%.6f"
             % (width, height, width, height, fps))
    # stderr is discarded on purpose. Stopping the show closes this pipe
    # while ffmpeg is still writing to it, and the resulting broken-pipe
    # complaints would print over the customer's console every time. A
    # genuinely unplayable file is caught by probe() before we get here.
    return subprocess.Popen(
        [ffmpeg, "-v", "error"] + seek + ["-i", path, "-vf", scale,
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=10 ** 8, **NO_WINDOW)


def close_video(proc):
    """Stop the decoder at once, then close its pipe. Killed, not asked
    to quit: ffmpeg blocked writing into a full pipe nobody reads any
    more cannot act on a polite SIGTERM, and every full screen toggle
    then waited out the whole timeout. A decoder has nothing to save."""
    proc.kill()
    proc.wait()
    proc.stdout.close()


def extract_audio(ffmpeg, path):
    """Decode the soundtrack to a temporary WAV, or None if there is no
    audio track. Extracted up front rather than streamed: pygame's mixer
    wants a file, and one pass over the audio costs a second or two at
    startup instead of risking a stall mid-show."""
    wav = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    wav.close()
    r = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", path,
                        "-vn", "-ac", "2", "-ar", "44100", wav.name],
                       capture_output=True, **NO_WINDOW)
    if r.returncode != 0 or os.path.getsize(wav.name) == 0:
        os.unlink(wav.name)
        return None
    return wav.name


# ---------------------------------------------------------------------
# Sequence playback
# ---------------------------------------------------------------------
def load_sequence(path):
    with open(path) as f:
        return [[float(t), d] for t, d in json.load(f)["frames"]]


def play_sequence(link, frames, clock, stop):
    """Send each recorded delta at its recorded time.

    Runs on its own thread. Waits are computed against the shared show
    clock rather than by adding up gaps, so a late send never pushes
    everything after it later still.
    """
    for t, delta in frames:
        wait = t - clock()
        if wait > 0:
            # Waking on the stop event rather than sleeping blind means
            # ESC takes effect immediately, even during a long still.
            if stop.wait(wait):
                return
        elif stop.is_set():
            return
        link.send(delta)
    link.send(NEUTRAL)


def heartbeat(link, stop):
    """Keep the firmware's link failsafe quiet while the show runs."""
    while not stop.wait(HEARTBEAT):
        link.send({"hb": 1})


# ---------------------------------------------------------------------
# Controller overlay (preview)
# ---------------------------------------------------------------------
FACE = {"A": (87, 179, 91), "B": (220, 78, 75), "X": (61, 134, 242), "Y": (238, 189, 34)}
DIM, LIT, BG = (90, 90, 100), (235, 235, 240), (16, 16, 18, 190)


def draw_overlay(pygame, screen, state, t, duration, font, rig=None):
    """The recorded controller state at time t, bottom left: sticks,
    triggers, d-pad and face buttons, lit when active. `rig` is the
    (status, ok) line about the controller rig, shown underneath."""
    k = screen.get_height() / 720.0
    W, H = int(380 * k), int(176 * k)
    panel = pygame.Surface((W, H), pygame.SRCALPHA)
    panel.fill(BG)

    def P(x, y):
        return int(x * k), int(y * k)

    def stick(cx, value):
        c, r = P(cx, 90), int(42 * k)
        pygame.draw.circle(panel, DIM, c, r, max(1, int(2 * k)))
        x, y = value
        lit = abs(x) > 0.01 or abs(y) > 0.01
        pygame.draw.circle(panel, LIT if lit else DIM,
                           (c[0] + int(x * 30 * k), c[1] + int(y * 30 * k)), int(14 * k))

    def trigger(x0, value):
        pygame.draw.rect(panel, DIM, (*P(x0, 32), int(84 * k), int(10 * k)), max(1, int(k)))
        if value > 0:
            pygame.draw.rect(panel, LIT, (*P(x0, 32), int(84 * k * value), int(10 * k)))

    stick(55, state["joyL"])
    stick(325, state["joyR"])
    trigger(13, state["trigL"])
    trigger(283, state["trigR"])
    # D-pad: a cross, the held arm lit.
    for name, (dx, dy) in (("up", (0, -1)), ("down", (0, 1)),
                           ("left", (-1, 0)), ("right", (1, 0))):
        x, y = P(145 + dx * 18, 90 + dy * 18)
        s = int(16 * k)
        pygame.draw.rect(panel, LIT if state["arrow"] == name else DIM,
                         (x - s // 2, y - s // 2, s, s))
    # Face buttons in their diamond.
    for name, (dx, dy) in (("Y", (0, -1)), ("A", (0, 1)), ("X", (-1, 0)), ("B", (1, 0))):
        c, r = P(235 + dx * 22, 90 + dy * 22), int(11 * k)
        on = state["button"] == name
        pygame.draw.circle(panel, FACE[name], c, r, 0 if on else max(1, int(2 * k)))
    label = font.render("%5.1f / %.1f s" % (t, duration), True, LIT)
    panel.blit(label, ((W - label.get_width()) // 2, int(6 * k)))
    if rig:
        text, ok = rig
        color = {True: (110, 200, 120), False: (230, 90, 80)}.get(ok, DIM)
        line = font.render(text, True, color)
        panel.blit(line, ((W - line.get_width()) // 2, int(146 * k)))
    screen.blit(panel, (int(16 * k), screen.get_height() - H - int(16 * k)))


# ---------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------
def pick_recording():
    """File dialog for a video, starting in enregistrements/ if present."""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        return None
    root = tk.Tk()
    root.withdraw()
    start = os.path.join(HERE, "enregistrements")
    path = filedialog.askopenfilename(
        title="Prévisualiser un enregistrement",
        initialdir=start if os.path.isdir(start) else HERE,
        filetypes=[("vidéo", "*.mp4 *.mkv *.webm *.mov *.avi"), ("tout", "*.*")])
    root.destroy()
    return path or None


def main():
    ap = argparse.ArgumentParser(description="Play a video with its controller sequence.")
    ap.add_argument("video", nargs="?", help="video file (default: VIDEO in the settings)")
    ap.add_argument("sequence", nargs="?",
                    help="sequence JSON (default: the video's name with .json)")
    ap.add_argument("port", nargs="?", help="serial port of the rig (default %s)" % PORT)
    ap.add_argument("--preview", action="store_true",
                    help="window, controller overlay, loop, rig optional")
    ap.add_argument("--window", action="store_true", help="a window instead of full screen")
    ap.add_argument("--fullscreen", action="store_true",
                    help="start the preview full screen (F toggles it at any time)")
    ap.add_argument("--loop", action="store_true", help="restart until stopped")
    ap.add_argument("--port", dest="port_opt", metavar="PORT",
                    help="serial port of the rig, e.g. COM5 (same as the 3rd argument); "
                    "in preview the rig moves only when a port is given")
    a = ap.parse_args()

    video = a.video
    if video is None:
        default = os.path.join(HERE, VIDEO)
        video = (pick_recording() if a.preview or not os.path.exists(default)
                 else default)
        if not video:
            return
    sequence = a.sequence or os.path.splitext(video)[0] + ".json"
    if a.sequence is None and a.video is None and not a.preview \
            and video == os.path.join(HERE, VIDEO):
        sequence = os.path.join(HERE, SEQUENCE)
    for f in (video, sequence):
        if not os.path.exists(f):
            sys.exit("file not found: %s" % f)

    fullscreen = a.fullscreen or (FULLSCREEN and not (a.preview or a.window))
    loop = LOOP or a.loop or a.preview
    overlay = a.preview

    try:
        import pygame
    except ImportError:
        sys.exit("pygame is required:  pip install pygame-ce")

    ffmpeg = find_ffmpeg()
    frames = load_sequence(sequence)
    out_of_sync = sync_warning(ffmpeg, video, sequence)
    if out_of_sync:
        print("! %s: the controls may not match the picture" % out_of_sync,
              file=sys.stderr)
    duration = frames[-1][0] if frames else 0.0
    # Preview: the rig moves only if a port is given, and an unreachable
    # one only shows in the overlay. Installation: the rig is required.
    port = a.port_opt or a.port
    if a.preview:
        link, rig_text, rig_ok = open_link(port, required=False)
    else:
        link, rig_text, rig_ok = open_link(port or PORT, required=True)

    pygame.init()
    pygame.display.set_caption("ghost-player — %s" % os.path.basename(video))

    def set_screen(full):
        """(screen, font) for full screen or the preview window."""
        pygame.mouse.set_visible(not full)
        # (0, 0) asks for the current desktop resolution. No SCALED flag:
        # ffmpeg already delivers frames at exactly this size, so there
        # is nothing for pygame to rescale — and SCALED rejects a zero size.
        scr = pygame.display.set_mode((0, 0) if full else PREVIEW_SIZE,
                                      pygame.FULLSCREEN if full else 0)
        return scr, pygame.font.Font(None, max(16, int(26 * scr.get_height() / 720)))

    screen, font = set_screen(fullscreen)
    width, height = screen.get_size()

    # Black holding screen: extracting the audio takes a moment on a
    # long film, and a customer should never see a desktop behind it.
    screen.fill((0, 0, 0))
    pygame.display.flip()

    _, _, src_fps, has_audio = probe(ffmpeg, video)
    # One rate is used for both the decode filter and the presentation
    # schedule below, so the two can never disagree about when a given
    # frame is due.
    fps = min(src_fps, MAX_FPS) if MAX_FPS else src_fps
    audio = extract_audio(ffmpeg, video) if has_audio else None
    if audio:
        pygame.mixer.init(frequency=44100)
        pygame.mixer.music.load(audio)
    print("playing%s — Q or Ctrl+C to stop, F full screen, D controller on screen"
          % (" in a loop" if loop else ""))

    stop = threading.Event()
    slow_warned = False
    frame_bytes = width * height * 3
    threads = []

    try:
        while True:
            proc = open_video(ffmpeg, video, width, height, fps)
            if audio:
                pygame.mixer.music.play()
            t0 = time.monotonic()
            clock = lambda: time.monotonic() - t0

            # Started per run so a looping show restarts the movements
            # in step with the picture.
            threads = [threading.Thread(target=play_sequence,
                                        args=(link, frames, clock, stop), daemon=True),
                       threading.Thread(target=heartbeat,
                                        args=(link, stop), daemon=True)]
            for t in threads:
                t.start()

            index = 0
            start_at = 0.0                    # where the current decoder started
            shown = dict(NEUTRAL)             # overlay state, rebuilt each pass
            next_delta = 0
            last_blit = 0.0                  # monotonic time of the last frame shown
            last_reseek = 0.0                # ...and of the last skip ahead
            while not stop.is_set():
                raw = proc.stdout.read(frame_bytes)
                if len(raw) < frame_bytes:
                    break                       # end of file
                index += 1

                toggle = False
                for e in pygame.event.get():
                    if e.type == pygame.QUIT:
                        stop.set()
                    elif e.type != pygame.KEYDOWN:
                        continue
                    elif e.key == pygame.K_ESCAPE and fullscreen and a.preview:
                        toggle = True           # ESC leaves full screen first
                    elif e.key in (pygame.K_ESCAPE, pygame.K_q):
                        stop.set()
                    elif e.key == pygame.K_f:
                        toggle = True
                    elif e.key in (pygame.K_d, pygame.K_o):
                        overlay = not overlay
                if stop.is_set():
                    break

                if toggle:
                    # New size: restart the decoder at this very instant,
                    # scaled for it. The sequence and the sound run on,
                    # untouched, on the same clock.
                    fullscreen = not fullscreen
                    screen, font = set_screen(fullscreen)
                    width, height = screen.get_size()
                    frame_bytes = width * height * 3
                    close_video(proc)
                    start_at = clock()
                    proc = open_video(ffmpeg, video, width, height, fps, start_at)
                    index = 0
                    continue

                # Present this frame at its own timestamp. If the machine
                # has fallen more than a frame behind, skip the blit and
                # move on: dropping a frame is invisible, while showing
                # every frame late would let the picture drift out of
                # sync with the controller for good.
                # But never skip for long: on a machine that decodes slower
                # than real time every frame is late, and skipping them all
                # left the window black. Show one at least every 0.2 s.
                due = start_at + index / fps
                now = time.monotonic()
                late = now - t0 - due
                if late > 1.0 and now - last_reseek > 5.0:
                    # The decoder cannot keep up (slow machine, huge file):
                    # catching up frame by frame would never happen, and
                    # the picture would trail the controls more and more.
                    # Restart it at the current instant instead, as for a
                    # change of size: a visible jump, but back in sync.
                    if not slow_warned:
                        print("! this machine decodes the video slower than real "
                              "time: skipping ahead to stay in sync", file=sys.stderr)
                        slow_warned = True
                    close_video(proc)
                    start_at = clock()
                    proc = open_video(ffmpeg, video, width, height, fps, start_at)
                    index = 0
                    last_reseek = now
                    continue
                if late > 1.0 / fps and now - last_blit < 0.2:
                    continue
                last_blit = now
                if late < 0:
                    time.sleep(-late)

                surf = pygame.image.frombuffer(raw, (width, height), "RGB")
                screen.blit(surf, (0, 0))
                if overlay:
                    now = clock()
                    while next_delta < len(frames) and frames[next_delta][0] <= now:
                        shown.update(frames[next_delta][1])
                        next_delta += 1
                    draw_overlay(pygame, screen, shown, min(now, duration), duration,
                                 font, (rig_text, rig_ok))
                    if out_of_sync:
                        line = font.render(out_of_sync, True, (255, 90, 90), (0, 0, 0))
                        screen.blit(line, (10, 10))
                pygame.display.flip()

            close_video(proc)
            if audio:
                pygame.mixer.music.stop()

            if stop.is_set() or not loop:
                break
            stop.set()                          # retire this run's threads
            for t in threads:
                t.join(timeout=1)
            stop.clear()
            # The pass may end with the video a hair before the sequence's
            # closing entry is due, which then never goes out: start the
            # next pass from neutral, not with a trigger still pulled.
            link.send(NEUTRAL)

    finally:
        # Runs on ESC, on a normal finish, and on any crash — the rig
        # must never be left holding an input.
        stop.set()
        for t in threads:
            t.join(timeout=1)
        link.close()
        pygame.quit()
        if audio:
            os.unlink(audio)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        # Ctrl+C: main()'s finally has already put the rig at neutral.
        pass
