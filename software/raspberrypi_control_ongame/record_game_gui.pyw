#!/usr/bin/env python3
"""Window for record_game.py: record a game without a terminal.

Double-click Enregistrer_une_partie.bat on Windows (it installs what is
needed and opens this window), or run `python3 record_game_gui.pyw`.

The window only collects the choices and runs record_game.py as a child
process, showing its output. A recording is ended through the child's
stdin ("q"), since Ctrl+C cannot be sent to a child process on Windows;
the recorder then finalises the video and writes the JSON itself.
Recordings go to the enregistrements/ folder next to this file.

Any error on start-up or in a button is shown in a dialog, printed to the
console and written to erreur.txt next to this file: launched without a
console (pythonw), a crash would otherwise vanish without a trace.
"""

import os
import queue
import signal
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ERROR_LOG = os.path.join(HERE, "erreur.txt")


def report_error(text):
    """Make an error visible whichever way the window was launched."""
    try:
        with open(ERROR_LOG, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass
    if sys.stderr:
        print(text, file=sys.stderr)
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk._default_root or tk.Tk()
        if root is not tk._default_root:
            root.withdraw()
        messagebox.showerror("Enregistrer une partie",
                             text[-1500:] + "\n\n(copie dans %s)" % ERROR_LOG)
    except Exception:
        pass


try:
    import tkinter as tk
    from tkinter import ttk, messagebox
except Exception:
    report_error(traceback.format_exc())
    sys.exit(1)

OUT_DIR = os.path.join(HERE, "enregistrements")
SCRIPT = os.path.join(HERE, "record_game.py")
WINDOWS = os.name == "nt"

def load_recorder():
    """record_game.py from this folder, by path: a module of the same name
    elsewhere on sys.path (an older copy in the current directory or in
    site-packages) must not be picked instead."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("record_game", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["record_game"] = module
    spec.loader.exec_module(module)
    missing = [n for n in ("video_sources", "audio_sources", "stop_on_stdin")
               if not hasattr(module, n)]
    if missing:
        raise RuntimeError(
            "%s est une ancienne version (il manque %s).\n"
            "Mettez a jour tout le dossier raspberrypi_control_ongame "
            "(git pull, ou re-telechargez-le en entier), pas seulement "
            "ce fichier." % (SCRIPT, ", ".join(missing)))
    return module


# The environment before record_game.py adds its SDL settings: on Linux
# it selects SDL's "dummy" video driver (the recorder opens no window),
# which would leave the preview playing in an invisible window.
PREVIEW_ENV = dict(os.environ)

try:
    record_game = load_recorder()  # sources and devices, same code as the CLI
except BaseException:
    report_error(traceback.format_exc())
    sys.exit(1)


def python_exe():
    """The console interpreter: under pythonw.exe a child would get no
    usable stdout, so its python.exe sibling runs the recorder (with no
    console window, see CREATE_NO_WINDOW below)."""
    exe = sys.executable
    if WINDOWS and os.path.basename(exe).lower() == "pythonw.exe":
        console = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.exists(console):
            return console
    return exe


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Enregistrer une partie")
        self.resizable(False, False)
        self.proc = None
        self.lines = queue.Queue()
        self.mode = None              # "rec" or "test" while a child runs
        self.last_video = None
        self.closing = False          # window closes once the child is done
        self.sync_warning = False     # the recorder reported lost frames

        pad = dict(padx=8, pady=4)
        form = ttk.Frame(self)
        form.pack(fill="x", **pad)

        ttk.Label(form, text="Nom").grid(row=0, column=0, sticky="w")
        self.name = tk.StringVar(value=self._new_name())
        ttk.Entry(form, textvariable=self.name, width=34).grid(row=0, column=1, sticky="we")

        ttk.Label(form, text="Image").grid(row=1, column=0, sticky="w")
        self.video_opts = record_game.video_sources()
        self.video = ttk.Combobox(form, state="readonly", width=32,
                                  values=[label for _, label in self.video_opts])
        self.video.current(0)
        self.video.grid(row=1, column=1, sticky="we")

        ttk.Label(form, text="Son").grid(row=2, column=0, sticky="w")
        self.audio_opts = record_game.audio_sources()
        self.audio = ttk.Combobox(form, state="readonly", width=32,
                                  values=[label for _, label in self.audio_opts])
        self.audio.current(0)
        self.audio.grid(row=2, column=1, sticky="we")

        ttk.Label(form, text="Départ").grid(row=3, column=0, sticky="w")
        start = ttk.Frame(form)
        start.grid(row=3, column=1, sticky="w")
        self.countdown = tk.IntVar(value=20)
        ttk.Spinbox(start, from_=0, to=300, width=5,
                    textvariable=self.countdown).pack(side="left")
        ttk.Label(start, text="secondes après Enregistrer (le temps de lancer le jeu)"
                  ).pack(side="left", padx=4)

        self.back_stop = tk.BooleanVar(value=True)
        ttk.Checkbutton(form, text="Arrêter avec le bouton Back de la manette",
                        variable=self.back_stop).grid(row=4, column=1, sticky="w")

        ttk.Label(form, text="Robot").grid(row=5, column=0, sticky="w")
        robot = ttk.Frame(form)
        robot.grid(row=5, column=1, sticky="w")
        self.port = ttk.Combobox(robot, state="readonly", width=28)
        self.port.pack(side="left")
        ttk.Button(robot, text="↻", width=3, command=self._scan_ports).pack(side="left", padx=4)
        self._scan_ports()

        self.preview_full = tk.BooleanVar(value=False)
        ttk.Checkbutton(form, text="Aperçu en plein écran (touche F ; D cache la manette)",
                        variable=self.preview_full).grid(row=6, column=1, sticky="w")

        btns = ttk.Frame(self)
        btns.pack(fill="x", **pad)
        self.rec_btn = ttk.Button(btns, text="● Enregistrer", command=self._toggle_rec)
        self.rec_btn.pack(side="left")
        self.test_btn = ttk.Button(btns, text="Tester la manette", command=self._toggle_test)
        self.test_btn.pack(side="left", padx=6)
        ttk.Button(btns, text="▶ Prévisualiser", command=self._preview).pack(side="left")
        ttk.Button(btns, text="Ouvrir le dossier", command=self._open_folder).pack(side="left",
                                                                            padx=6)

        self.status = ttk.Label(self, text="Prêt. Branchez la manette, puis Enregistrer.",
                                font=("TkDefaultFont", 11, "bold"))
        self.status.pack(fill="x", **pad)

        self.log = tk.Text(self, height=12, width=72, state="disabled")
        self.log.pack(fill="both", **pad)

        self.protocol("WM_DELETE_WINDOW", self._quit)
        # Ctrl+C (or the terminal closed) where the launcher was started:
        # stop the recording cleanly, as the Stop button does, then close.
        # Without this Tk turns Ctrl+C into an error and the recorder, also
        # hit by it, could lose the window it prints to mid-stop.
        self.signalled = False
        for sig in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
            if hasattr(signal, sig):
                signal.signal(getattr(signal, sig),
                              lambda *_: setattr(self, "signalled", True))
        self.after(100, self._poll)

    def report_callback_exception(self, *exc):
        # Errors in a button or a timer: shown instead of lost.
        report_error("".join(traceback.format_exception(*exc)))

    # -- child process --------------------------------------------------
    def _new_name(self):
        return time.strftime("partie_%Y%m%d_%H%M%S")

    def _start(self, args, mode):
        flags = subprocess.CREATE_NO_WINDOW if WINDOWS else 0
        self.proc = subprocess.Popen(
            [python_exe(), "-u", SCRIPT, "--stdin-stop"] + args,
            cwd=HERE, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, creationflags=flags,
            # A pipe would otherwise get the Windows ANSI code page,
            # which cannot carry the "●" the status line is spotted by.
            env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        self.mode = mode
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()

    def _reader(self, proc):
        # The recorder rewrites its status line with "\r": split on both.
        buf = b""
        while True:
            chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(1)
            if not chunk:
                break
            buf += chunk
            while True:
                cut = min((i for i in (buf.find(b"\n"), buf.find(b"\r")) if i >= 0), default=-1)
                if cut < 0:
                    break
                line, buf = buf[:cut], buf[cut + 1:]
                if line.strip():
                    self.lines.put(line.decode("utf-8", "replace"))
            # The counter line only ends when the next one starts: show it now.
            if "● rec".encode() in buf or b"starting in" in buf:
                self.lines.put(buf.decode("utf-8", "replace"))
        if buf.strip():
            self.lines.put(buf.decode("utf-8", "replace"))
        proc.wait()
        self.lines.put(None)          # child finished

    def _stop(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.write(b"q\n")
                self.proc.stdin.flush()
            except OSError:
                pass
            self.status.config(text="Arrêt… finalisation de la vidéo")

    # -- buttons --------------------------------------------------------
    def _toggle_rec(self):
        if self.mode == "rec":
            self._stop()
            return
        if self.mode:
            return
        # A file name valid on Windows too: no \ / : * ? " < > |, no
        # trailing dot or space, no .mp4 / .json typed in.
        name = self.name.get().strip()
        if name.lower().endswith((".mp4", ".json")):
            name = os.path.splitext(name)[0]
        name = "".join("_" if c in '\\/:*?"<>|' or ord(c) < 32 else c
                       for c in name).rstrip(". ") or self._new_name()
        self.name.set(name)
        os.makedirs(OUT_DIR, exist_ok=True)
        path = os.path.join(OUT_DIR, name)
        if (os.path.exists(path + ".json") or os.path.exists(path + ".mp4")) \
                and not messagebox.askyesno(
                    "Enregistrer", "%s existe déjà. Le remplacer ?" % name):
            return
        source = self.video_opts[self.video.current()][0]
        audio = self.audio_opts[self.audio.current()][0]
        args = [path, "--source", source]
        if audio:
            args += ["--audio", audio]
        if self.back_stop.get():
            args += ["--stop-button", "back"]
        try:
            wait = max(0, int(self.countdown.get()))
        except (tk.TclError, ValueError):
            wait = 20
        args += ["--countdown", str(wait)]
        self.last_video = path + ".mp4" if source != "none" else path + ".json"
        self.sync_warning = False
        self._clear_log()
        self._start(args, "rec")
        self.rec_btn.config(text="■ Arrêter")
        self.test_btn.state(["disabled"])
        self.status.config(text="Départ…")

    def _toggle_test(self):
        if self.mode == "test":
            self._stop()
            return
        if self.mode:
            return
        self._clear_log()
        self._start(["--test"], "test")
        self.test_btn.config(text="Arrêter le test")
        self.rec_btn.state(["disabled"])
        self.status.config(text="Bougez les sticks et appuyez sur les boutons…")

    def _scan_ports(self):
        """List the serial ports; the ESP32 of the rig is picked when seen."""
        self.port_opts = [("", "aucun (aperçu seul)")]
        try:
            from serial.tools import list_ports
            # hwid "n/a": the legacy ttyS* entries Linux lists for every
            # possible UART, with no device behind them.
            ports = sorted((p for p in list_ports.comports() if p.hwid != "n/a"),
                           key=lambda p: p.device)
            for p in ports:
                self.port_opts.append((p.device, "%s  %s" % (p.device, p.description or "")))
            # Espressif's USB vendor id: the ESP32-C3's own USB port.
            esp = [i for i, p in enumerate(ports, 1) if p.vid == 0x303A]
        except ImportError:
            esp = []
        self.port.config(values=[label for _, label in self.port_opts])
        self.port.current(esp[0] if esp else 0)

    def _preview(self):
        """Open show.py in preview: the last recording, or one to pick.
        With a robot port chosen, the rig plays the moves at the same time."""
        args = [os.path.join(HERE, "show.py"), "--preview"]
        port = self.port_opts[self.port.current()][0]
        if port:
            args += ["--port", port]
        if self.preview_full.get():
            args.append("--fullscreen")
        if self.last_video and self.last_video.endswith(".mp4") \
                and os.path.exists(self.last_video):
            args.insert(1, self.last_video)
        # Its own process: closing the preview never touches a recording.
        subprocess.Popen([python_exe()] + args, cwd=HERE, env=PREVIEW_ENV,
                         creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0)

    def _open_folder(self):
        os.makedirs(OUT_DIR, exist_ok=True)
        if WINDOWS:
            os.startfile(OUT_DIR)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", OUT_DIR])

    # -- display --------------------------------------------------------
    def _poll(self):
        if self.signalled:            # handled here, in Tk's own thread
            self.signalled = False
            self._quit_on_signal()
        try:
            while True:
                line = self.lines.get_nowait()
                if line is None:
                    self._finished()
                elif "● rec" in line:
                    if not self.closing:
                        self.status.config(text=line.strip())   # live counter
                elif "finalising video" in line:
                    n = line.split("…", 1)[-1].strip()
                    self.status.config(text="Finalisation de la vidéo… %s" % n
                                       + (" (la fenêtre se fermera toute seule)"
                                          if self.closing else ""))
                elif line.startswith("! SYNC"):
                    self.sync_warning = True
                    self._append(line)
                elif "starting in" in line:
                    n = line.split("starting in", 1)[1].split("s", 1)[0].strip()
                    self.status.config(text="Départ dans %s s : lancez le jeu" % n)
                else:
                    self._append(line)
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _finished(self):
        if self.closing:              # asked to quit: the video is now complete
            self.destroy()
            return
        ok = self.proc.returncode == 0
        self.proc_status = self.proc.returncode
        mode, self.mode, self.proc = self.mode, None, None
        self.rec_btn.config(text="● Enregistrer")
        self.test_btn.config(text="Tester la manette")
        self.rec_btn.state(["!disabled"])
        self.test_btn.state(["!disabled"])
        if mode == "rec":
            if self.proc_status == record_game.CANCELLED:
                self.status.config(text="Annulé avant le départ : rien d'enregistré")
            elif self.proc_status == record_game.STOPPED_EARLY:
                self.status.config(text="Arrêté tout seul (voir ci-dessous) : vidéo et "
                                   "commandes gardées, synchronisées")
            elif ok and self.sync_warning:
                self.status.config(text="Terminé, mais des images ont été perdues : "
                                   "vérifiez avec Prévisualiser")
            elif ok:
                self.status.config(text="Terminé : %s" % os.path.basename(self.last_video))
                self._append("→ dans record.py : load %s" % self.last_video)
            else:
                self.status.config(text="Erreur : voir le détail ci-dessous")
            self.name.set(self._new_name())
        else:
            self.status.config(text="Prêt.")

    def _append(self, line):
        self.log.config(state="normal")
        self.log.insert("end", line + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    def _clear_log(self):
        self.log.config(state="normal")
        self.log.delete("1.0", "end")
        self.log.config(state="disabled")

    def _quit_on_signal(self):
        """Ctrl+C in the terminal: like closing the window, without the
        question. The recorder finalises the video and writes the JSON,
        then the window closes in _finished(). A second Ctrl+C changes
        nothing: the video is never cut short."""
        if not self.proc:
            self.destroy()
            return
        if self.closing:
            return
        self.closing = True
        self._stop()
        self.status.config(text="Ctrl+C : finalisation de la vidéo… "
                           "la fenêtre se fermera toute seule")
        print("Ctrl+C : arrêt de l'enregistrement, finalisation de la vidéo "
              "et du JSON…", file=sys.stderr, flush=True)

    def _quit(self):
        """Never kill the recorder: it stops ffmpeg itself and waits for
        the video to be complete; the window closes in _finished()."""
        if not self.proc:
            self.destroy()
            return
        if self.closing:              # second click on ✕ while finalising
            if messagebox.askyesno(
                    "Quitter", "La vidéo est encore en cours de finalisation.\n"
                    "Fermer maintenant peut la rendre illisible. Forcer la fermeture ?",
                    icon="warning", default="no"):
                self.proc.kill()
                self.destroy()
            return
        if self.mode == "rec" and not messagebox.askyesno(
                "Quitter", "Un enregistrement est en cours. L'arrêter et quitter ?"):
            return
        self.closing = True
        self._stop()
        self.status.config(text="Finalisation de la vidéo… la fenêtre se fermera toute seule")


if __name__ == "__main__":
    try:
        App().mainloop()
    except Exception:
        report_error(traceback.format_exc())
        sys.exit(1)
