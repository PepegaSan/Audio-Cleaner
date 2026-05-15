#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Plus-Variante: Drag&Drop (tkinterdnd2), Videovorschau (OpenCV + OpenCL), Schnitt + Audio säubern.

Optional DeepFilterNet: ``deep-filter.exe`` im App-Ordner, PATH oder PyPI
``deepfilternet``. Standard: nur DeepFilter-Ton + Video mux; optional kann
die FFmpeg-Preset-Kette danach noch auf den Ton laufen.

Optionale Pakete: pip install tkinterdnd2 opencv-python
Binary: ffmpeg, ffprobe, ffplay (Ton in der Plus-Vorschau); DeepFilterNet: deep-filter.exe oder df-Paket
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any, Callable

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    _HAS_DND = True
except ImportError:
    DND_FILES = None  # type: ignore[assignment]
    TkinterDnD = None  # type: ignore[assignment]
    _HAS_DND = False

from audio_clean_core import (
    HELP_VIDEO_BITRATE,
    HELP_VIDEO_CODEC,
    VIDEO_CODEC_ITEMS,
    adjust_export_returncode_if_output_ok,
    boost_db_from_percent,
    build_export_command,
    build_mux_external_wav_command,
    clean_params_from_simple,
    effective_video_codec,
    expected_mux_duration_seconds,
    has_audio_stream,
    has_video_stream,
    nvenc_windows_two_step_active,
    probe_duration,
    probe_video_bitrate_kbps,
    run_export_nvenc_two_step_windows,
    run_mux_nvenc_two_step_windows,
    run_ffmpeg,
    video_codec_needs_bitrate,
    which_ffplay,
    which_ffprobe,
    which_ffmpeg,
)
from deepfilter_bridge import run_deepfilter_pipeline
from audio_clean_ui_common import (
    CONFIG_PLUS,
    apply_neutral_ttk,
    bind_geometry_save,
    make_info_handler,
    restore_window,
)

ROOT_DIR = Path(__file__).resolve().parent
PREVIEW_CFG = ROOT_DIR / "preview_plus.json"

HELP_PREVIEW_TON = """
Ton in der Vorschau läuft über ffplay (liegt meist im gleichen Ordner wie ffmpeg).

• „Minifenster“: ein sehr kleines Fenster außerhalb des sichtbaren Bereichs — unter Windows oft nötig, damit SDL überhaupt Ton ausgibt.

• „Ohne Fenster“ (-nodisp): funktioniert manchmal, manchmal nicht — bei fehlendem Ton zuerst Minifenster probieren.

• Eigener ffplay-Pfad: falls ffplay nicht im PATH ist, volle Pfadangabe zur ffplay.exe.

• SDL-Audio: unter Windows wird bei „auto“ standardmäßig DirectSound gesetzt; bei Problemen „wasapi“ probieren (nach Speichern Vorschau neu starten).

• Ohne Ton: Im Protokoll erscheinen Zeilen mit [ffplay] — dort steht, warum ffplay abbricht.
""".strip()


def _opencv_import():
    """Liefert cv2 oder None."""
    try:
        import cv2

        return cv2
    except ImportError:
        return None


class _OpenCvScenePreview:
    """Szene-Vorschau: Bild per OpenCV (optional OpenCL), Ton per ffplay (FFmpeg-Bundle)."""

    _pump_ms = 33

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._stop_ev = threading.Event()
        self._lock = threading.Lock()
        self._latest_rgb: Any = None
        self._latest_pos_sec = 0.0
        self._seek_abs_sec: float | None = None
        self._active = False
        self._canvas: tk.Canvas | None = None
        self._photo: tk.PhotoImage | None = None
        self._root: tk.Misc | None = None
        self._after_id: str | None = None
        self._disp_w = 640
        self._disp_h = 360
        self._video_path = ""
        self._ffplay_proc: subprocess.Popen | None = None
        self._log: Callable[[str], None] | None = None
        self._audio_logged = False
        self._audio_enabled = False
        self._ffplay_exe = ""
        self._ffplay_display_mode = "minwin"
        self._sdl_audiodriver = ""
        self._ffplay_start_lock = threading.Lock()
        self._win_nodisp_note = False

    @property
    def running(self) -> bool:
        return self._active

    def _resize_dims(self, fh: float, fw: float) -> tuple[int, int]:
        dw, dh = max(160, self._disp_w), max(90, self._disp_h)
        if fw <= 1 or fh <= 1:
            return dw, dh
        scale = min(dw / fw, dh / fh, 1.0)
        nw = max(1, int(fw * scale))
        nh = max(1, int(fh * scale))
        return nw, nh

    def _process_bgr(self, cv2: Any, frame: Any, use_ocl: bool) -> Any:
        fh, fw = frame.shape[:2]
        nw, nh = self._resize_dims(float(fh), float(fw))
        if use_ocl:
            u = cv2.UMat(frame)
            u = cv2.resize(u, (nw, nh), interpolation=cv2.INTER_AREA)
            u = cv2.cvtColor(u, cv2.COLOR_BGR2RGB)
            return u.get()
        small = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_AREA)
        return cv2.cvtColor(small, cv2.COLOR_BGR2RGB)

    def _stop_ffplay(self) -> None:
        with self._ffplay_start_lock:
            proc = self._ffplay_proc
            self._ffplay_proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass

    def _ffplay_stderr_reader(self, proc: subprocess.Popen) -> None:
        root = self._root
        log_fn = self._log
        if proc.stderr is None or not log_fn or root is None:
            return

        def loop() -> None:
            try:
                for raw in iter(proc.stderr.readline, b""):
                    if not raw:
                        break
                    text = raw.decode("utf-8", errors="replace").rstrip()
                    if text:
                        root.after(0, lambda t=text: log_fn(f"[ffplay] {t}\n"))
            except OSError:
                pass
            try:
                proc.stderr.close()
            except OSError:
                pass

        threading.Thread(target=loop, daemon=True).start()

    def _start_ffplay_at(self, start_sec: float) -> None:
        """Nur Audiostream (``-vn``), parallel zur OpenCV-Bildvorschau."""
        if not self._active or not self._audio_enabled:
            return
        path = self._video_path
        if not path or not self._ffplay_exe:
            return

        mode = (self._ffplay_display_mode or "minwin").strip().lower()
        if mode not in ("minwin", "nodisp"):
            mode = "minwin"
        if os.name == "nt" and mode == "nodisp":
            mode = "minwin"
            if self._log and not self._win_nodisp_note:
                self._win_nodisp_note = True
                self._log(
                    "[Vorschau] Unter Windows wird für ffplay kein -nodisp verwendet "
                    "(SDL spielt dort oft keinen Ton) — Minifenster außerhalb des Bildschirms.\n"
                )

        env = os.environ.copy()
        sdl = (self._sdl_audiodriver or "").strip().lower()
        if sdl in ("", "auto") and os.name == "nt":
            env["SDL_AUDIODRIVER"] = "directsound"
        elif sdl not in ("", "auto"):
            env["SDL_AUDIODRIVER"] = sdl

        cmd: list[str] = [
            self._ffplay_exe,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-volume",
            "100",
        ]
        if mode == "nodisp":
            cmd.append("-nodisp")
        else:
            cmd.extend(
                [
                    "-left",
                    "-32000",
                    "-top",
                    "-32000",
                    "-x",
                    "480",
                    "-y",
                    "270",
                    "-noborder",
                    "-window_title",
                    "acc-audio-preview",
                ]
            )
        if start_sec > 0.05:
            cmd.extend(["-ss", f"{start_sec:.3f}"])
        cmd.extend(["-i", path, "-vn", "-autoexit"])

        self._stop_ffplay()

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=env,
            )
        except OSError as e:
            if self._log:
                self._log(f"[ffplay] Start fehlgeschlagen: {e}\n")
            return

        if not self._active:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
            return

        with self._ffplay_start_lock:
            self._ffplay_proc = proc
        self._ffplay_stderr_reader(proc)

        if self._log and not self._audio_logged:
            self._log(
                "[Vorschau] ffplay für Ton gestartet — bei Problemen Protokoll (Zeilen [ffplay]) prüfen.\n"
                f"[ffplay] Befehl: {' '.join(cmd)}\n"
            )
            self._audio_logged = True

        def _check_early_exit() -> None:
            with self._ffplay_start_lock:
                cur = self._ffplay_proc
            if cur is not proc:
                return
            try:
                rc = proc.poll()
            except OSError:
                return
            if rc is not None and self._log:
                self._log(f"[ffplay] Prozess sofort beendet (Code {rc}). Siehe Meldungen [ffplay] oben.\n")

        if self._root:
            self._root.after(700, _check_early_exit)

    def _worker(self, path: str, cv2: Any, use_ocl: bool, log: Callable[[str], None]) -> None:
        cap = cv2.VideoCapture(path)
        try:
            if not cap.isOpened():
                log("[Vorschau] Datei konnte nicht geöffnet werden.\n")
                return
            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            frame_delay = max(0.012, min(0.12, 1.0 / max(fps, 1.0)))
            while not self._stop_ev.is_set():
                with self._lock:
                    sk = self._seek_abs_sec
                    if sk is not None:
                        cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, sk) * 1000.0)
                        self._seek_abs_sec = None
                ok, frame = cap.read()
                if not ok or frame is None:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    if self._audio_enabled and self._ffplay_exe:
                        self._start_ffplay_at(0.0)
                    time.sleep(0.05)
                    continue
                rgb = self._process_bgr(cv2, frame, use_ocl)
                pos = float(cap.get(cv2.CAP_PROP_POS_MSEC) or 0.0) / 1000.0
                with self._lock:
                    self._latest_rgb = rgb
                    self._latest_pos_sec = pos
                time.sleep(frame_delay)
        finally:
            cap.release()

    def _pump(self) -> None:
        self._after_id = None
        if not self._active or not self._root or not self._canvas:
            return
        rgb = None
        with self._lock:
            if self._latest_rgb is not None:
                rgb = self._latest_rgb.copy()
        if rgb is not None:
            h, w = rgb.shape[0], rgb.shape[1]
            try:
                ppm = b"P6 %d %d 255\n" % (w, h) + rgb.tobytes(order="C")
                self._photo = tk.PhotoImage(data=ppm.decode("latin-1"), master=self._canvas)
                self._canvas.delete("all")
                self._canvas.create_image(w // 2, h // 2, image=self._photo)
            except (tk.TclError, ValueError, OSError):
                pass
        if self._active and self._root:
            self._after_id = self._root.after(self._pump_ms, self._pump)

    def _on_canvas_configure(self, event: tk.Event) -> None:
        try:
            w = max(160, int(event.width))
            h = max(90, int(event.height))
        except (tk.TclError, ValueError, TypeError):
            return
        with self._lock:
            self._disp_w, self._disp_h = w, h

    def start(
        self,
        video_path: str,
        player_frame: tk.Frame,
        root: tk.Misc,
        log: Callable[[str], None],
        *,
        audio_enabled: bool = True,
        ffplay_executable: str = "",
        ffplay_display_mode: str = "minwin",
        sdl_audiodriver: str = "",
    ) -> bool:
        self.stop()
        cv2 = _opencv_import()
        if cv2 is None:
            log("[Vorschau] Bitte opencv-python installieren: pip install opencv-python\n")
            return False
        exe = (ffplay_executable or "").strip().strip('"') or (which_ffplay() or "")
        self._audio_enabled = bool(audio_enabled) and bool(exe)
        self._ffplay_exe = exe
        self._ffplay_display_mode = (ffplay_display_mode or "minwin").strip().lower()
        if self._ffplay_display_mode not in ("minwin", "nodisp"):
            self._ffplay_display_mode = "minwin"
        sdl = (sdl_audiodriver or "").strip().lower()
        self._sdl_audiodriver = "" if sdl in ("", "auto") else sdl
        use_ocl = False
        try:
            if cv2.ocl.haveOpenCL():
                cv2.ocl.setUseOpenCL(True)
                use_ocl = bool(cv2.ocl.useOpenCL())
                log("[Vorschau] OpenCL ist aktiv (OpenCV).\n")
            else:
                log("[Vorschau] OpenCL nicht verfügbar — CPU-Rendering.\n")
        except Exception:
            log("[Vorschau] OpenCL-Status unbekannt — CPU-Rendering.\n")

        self._root = root
        for ch in player_frame.winfo_children():
            ch.destroy()
        self._canvas = tk.Canvas(
            player_frame,
            width=640,
            height=360,
            highlightthickness=0,
            bg="#101010",
        )
        self._canvas.pack(fill=tk.BOTH, expand=True)
        self._canvas.bind("<Configure>", self._on_canvas_configure)

        self._video_path = video_path
        self._log = log
        self._audio_logged = False
        if audio_enabled and not exe:
            log("[Vorschau] ffplay nicht gefunden — nur Bild (PATH oder Pfad in den Einstellungen).\n")
        self._stop_ev.clear()
        self._active = True
        self._thread = threading.Thread(
            target=self._worker,
            args=(video_path, cv2, use_ocl, log),
            daemon=True,
        )
        self._thread.start()
        self._after_id = root.after(self._pump_ms, self._pump)
        if self._audio_enabled:
            self._start_ffplay_at(0.0)
        return True

    def time_pos(self) -> float | None:
        if not self._active:
            return None
        with self._lock:
            return float(self._latest_pos_sec)

    def seek(self, sec: float) -> None:
        s = max(0.0, float(sec))
        with self._lock:
            self._seek_abs_sec = s
        if self._audio_enabled:
            self._start_ffplay_at(s)

    def stop(self) -> None:
        self._active = False
        self._stop_ffplay()
        self._stop_ev.set()
        if self._thread is not None:
            self._thread.join(timeout=4.0)
            self._thread = None
        self._stop_ev.clear()
        if self._root and self._after_id:
            try:
                self._root.after_cancel(self._after_id)
            except (tk.TclError, ValueError):
                pass
        self._after_id = None
        with self._lock:
            self._latest_rgb = None
            self._seek_abs_sec = None
        if self._canvas:
            try:
                self._canvas.destroy()
            except tk.TclError:
                pass
        self._canvas = None
        self._photo = None
        self._root = None
        self._video_path = ""
        self._log = None
        self._audio_logged = False
        self._audio_enabled = False
        self._ffplay_exe = ""
        self._ffplay_display_mode = "minwin"
        self._sdl_audiodriver = ""
        self._win_nodisp_note = False


class PlusShell:
    """Rahmenfenster + Inhalt (damit Root TkinterDnD.Tk sein kann)."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("Audio säubern (plus)")
        root.minsize(900, 640)

        self._ffmpeg = which_ffmpeg()
        self._ffprobe = which_ffprobe()
        self._opencv_ok = _opencv_import() is not None

        self._pv_audio = tk.BooleanVar(value=True)
        self._pv_ffplay_mode = tk.StringVar(value="minwin")
        self._pv_ffplay_cmd = tk.StringVar(value="")
        self._pv_sdl_audio = tk.StringVar(value="auto")
        self._load_preview_settings()

        self._in = tk.StringVar()
        self._out = tk.StringVar()
        self._dur = 0.0
        self._t0 = tk.DoubleVar(value=0.0)
        self._t1 = tk.DoubleVar(value=0.0)

        self._preset = tk.StringVar(value="mid")
        self._focus_echo = tk.BooleanVar(value=False)
        self._focus_noise = tk.BooleanVar(value=False)
        self._boost_pct = tk.DoubleVar(value=116.67)
        self._use_df = tk.BooleanVar(value=False)
        self._df_then_ffmpeg = tk.BooleanVar(value=False)
        self._v_bitrate_kbps = tk.IntVar(value=4000)

        self._cancel = threading.Event()
        self._worker: threading.Thread | None = None
        self._geo_holder: list[str | None] = [None]
        self._cfg = ROOT_DIR / CONFIG_PLUS
        self._preview = _OpenCvScenePreview()

        self._holder = ttk.Frame(root, padding=10)
        self._holder.pack(fill=tk.BOTH, expand=True)
        self._build_inner(self._holder)

        apply_neutral_ttk(root)
        restore_window(root, self._cfg)
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        bind_geometry_save(root, self._cfg, self._geo_holder)

        if _HAS_DND:
            try:
                root.drop_target_register(DND_FILES)
                root.dnd_bind("<<Drop>>", self._on_drop)
            except tk.TclError:
                pass
        self._drop_hint = (
            "Datei hierher ziehen (tkinterdnd2 aktiv)."
            if _HAS_DND
            else "Drag&Drop aus — bitte `pip install tkinterdnd2` installieren."
        )

        self._lbl_drop.configure(text=self._drop_hint)
        self._refresh_preview_banner()
        self._sync_video_cap_ui()

    def _load_preview_settings(self) -> None:
        try:
            data = json.loads(PREVIEW_CFG.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return
        if not isinstance(data, dict):
            return
        if "preview_audio" in data:
            self._pv_audio.set(bool(data["preview_audio"]))
        m = (data.get("ffplay_mode") or "").strip().lower()
        if m in ("nodisp", "minwin"):
            self._pv_ffplay_mode.set(m)
        if isinstance(data.get("ffplay_path"), str):
            self._pv_ffplay_cmd.set(data["ffplay_path"].strip())
        sa = (data.get("sdl_audiodriver") or "").strip().lower()
        if sa in ("", "auto", "directsound", "wasapi"):
            self._pv_sdl_audio.set("auto" if sa in ("", "auto") else sa)

    def _save_preview_settings(self, *, silent: bool = False) -> None:
        try:
            PREVIEW_CFG.write_text(
                json.dumps(
                    {
                        "preview_audio": bool(self._pv_audio.get()),
                        "ffplay_mode": self._pv_ffplay_mode.get().strip(),
                        "ffplay_path": self._pv_ffplay_cmd.get().strip(),
                        "sdl_audiodriver": (self._pv_sdl_audio.get() or "auto").strip(),
                    },
                    indent=0,
                ),
                encoding="utf-8",
            )
        except OSError as e:
            if not silent:
                messagebox.showwarning("Speichern", f"Konnte Einstellungen nicht schreiben:\n{e}")
            return
        self._refresh_preview_banner()
        if not silent:
            self._logln("[Vorschau-Einstellungen] gespeichert (preview_plus.json).\n")

    def _effective_ffplay(self) -> str | None:
        raw = (self._pv_ffplay_cmd.get() or "").strip().strip('"')
        if raw:
            p = Path(raw)
            if p.is_file():
                return str(p)
            w = shutil.which(raw)
            return w or raw
        return which_ffplay()

    def _browse_ffplay(self) -> None:
        p = filedialog.askopenfilename(
            title="ffplay.exe wählen",
            filetypes=[("Programm", "*.exe"), ("Alle", "*.*")],
        )
        if p:
            self._pv_ffplay_cmd.set(p)
            self._refresh_preview_banner()

    def _refresh_preview_banner(self) -> None:
        ff = self._effective_ffplay()
        if not self._opencv_ok:
            self._lbl_preview.configure(
                text="opencv-python fehlt — pip install opencv-python — oder Start/Ende nur per Zahlen setzen."
            )
            return
        if ff:
            self._lbl_preview.configure(
                text="Vorschau: Bild per OpenCV (OpenCL falls möglich). Ton per ffplay — Einstellungen darunter anpassbar."
            )
        else:
            self._lbl_preview.configure(
                text="OpenCV-Vorschau; ffplay nicht gefunden — nur Bild (ffplay mit FFmpeg installieren oder Pfad setzen)."
            )

    def _vcodec_id(self) -> str:
        i = self._combo_v.current()
        if i is None or i < 0:
            return VIDEO_CODEC_ITEMS[0][0]
        return VIDEO_CODEC_ITEMS[int(i)][0]

    def _on_vcodec_changed(self, _event: object | None = None) -> None:
        self._sync_video_bitrate_ui()

    def _sync_video_bitrate_ui(self) -> None:
        cid = self._vcodec_id()
        need = video_codec_needs_bitrate(cid)
        try:
            self._v_br_spin.configure(state=("normal" if need else "disabled"))
        except tk.TclError:
            pass

    def _sync_video_cap_ui(self) -> None:
        p = self._in.get().strip()
        if not self._ffprobe or not p or not Path(p).is_file():
            self._combo_v.configure(state="disabled")
            self._sync_video_bitrate_ui()
            return
        try:
            hv = has_video_stream(self._ffprobe, p)
        except OSError:
            hv = False
        self._combo_v.configure(state="readonly" if hv else "disabled")
        if hv and self._ffprobe:
            kb = probe_video_bitrate_kbps(self._ffprobe, p)
            if kb is not None:
                kb = max(500, min(50000, int(round(kb / 200.0)) * 200))
                self._v_bitrate_kbps.set(kb)
        self._sync_video_bitrate_ui()

    def _build_inner(self, outer: ttk.Frame) -> None:
        outer.columnconfigure(0, weight=1)

        head = ttk.Frame(outer)
        head.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(
            head,
            text="SZENE: Start/Ende per Vorschau oder Zahlen. Ohne DeepFilter: FFmpeg-Preset. Mit DeepFilter: standardmäßig nur DeepFilter-Ton (optional Preset danach).",
            wraplength=860,
        ).pack(anchor="w")
        self._lbl_drop = ttk.Label(head, text="", font=("Segoe UI", 9))
        self._lbl_drop.pack(anchor="w", pady=(2, 0))
        self._lbl_preview = ttk.Label(head, text="", font=("Segoe UI", 9))
        self._lbl_preview.pack(anchor="w")

        mid = ttk.Frame(outer)
        mid.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        mid.columnconfigure(0, weight=1)

        self._player = tk.Frame(mid, width=640, height=360, bg="#000000")
        self._player.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self._player.grid_propagate(False)

        pctrl = ttk.Frame(mid)
        pctrl.grid(row=1, column=0, sticky="ew")
        ttk.Button(pctrl, text="Vorschau starten", command=self._preview_start).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(pctrl, text="Vorschau stoppen", command=self._preview_stop).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(pctrl, text="Marke Start ← aktuelle Zeit", command=self._mark_in).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(pctrl, text="Marke Ende ← aktuelle Zeit", command=self._mark_out).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(pctrl, text="Zur aktuellen Zeit springen", command=self._seek_ui).pack(side=tk.LEFT)

        pv_opt = ttk.LabelFrame(mid, text="Vorschau-Ton (ffplay)", padding=6)
        pv_opt.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        pv_opt.columnconfigure(1, weight=1)
        ttk.Checkbutton(pv_opt, text="Ton während der Vorschau", variable=self._pv_audio).grid(
            row=0, column=0, columnspan=4, sticky="w"
        )
        ttk.Label(pv_opt, text="Darstellung").grid(row=1, column=0, sticky="w", pady=(4, 0))
        rfm = ttk.Frame(pv_opt)
        rfm.grid(row=1, column=1, columnspan=3, sticky="w", padx=(6, 0), pady=(4, 0))
        ttk.Radiobutton(rfm, text="Minifenster (empfohlen)", value="minwin", variable=self._pv_ffplay_mode).pack(
            side=tk.LEFT, padx=(0, 10)
        )
        ttk.Radiobutton(rfm, text="Ohne Fenster (-nodisp)", value="nodisp", variable=self._pv_ffplay_mode).pack(
            side=tk.LEFT
        )
        ttk.Label(pv_opt, text="ffplay.exe").grid(row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(pv_opt, textvariable=self._pv_ffplay_cmd, width=48).grid(
            row=2, column=1, columnspan=2, sticky="ew", padx=(6, 4), pady=(6, 0)
        )
        ttk.Button(pv_opt, text="…", width=3, command=self._browse_ffplay).grid(row=2, column=3, sticky="e", pady=(6, 0))
        ttk.Label(pv_opt, text="SDL-Audio").grid(row=3, column=0, sticky="w", pady=(4, 0))
        self._cb_sdl = ttk.Combobox(
            pv_opt,
            state="readonly",
            width=14,
            values=("auto", "directsound", "wasapi"),
            textvariable=self._pv_sdl_audio,
        )
        self._cb_sdl.grid(row=3, column=1, sticky="w", padx=(6, 0), pady=(4, 0))
        pvs = ttk.Frame(pv_opt)
        pvs.grid(row=3, column=2, columnspan=2, sticky="e", pady=(4, 0))
        ttk.Button(pvs, text="Speichern", command=self._save_preview_settings).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(
            pvs,
            text="(i)",
            width=3,
            command=make_info_handler("Vorschau-Ton", HELP_PREVIEW_TON),
        ).pack(side=tk.RIGHT)

        time_fr = ttk.LabelFrame(outer, text="Schnitt (Sekunden, absolut zur Datei)", padding=8)
        time_fr.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        time_fr.columnconfigure(1, weight=1)
        ttk.Label(time_fr, text="Start").grid(row=0, column=0, sticky="w")
        tk.Spinbox(
            time_fr,
            textvariable=self._t0,
            from_=0,
            to=1e9,
            increment=0.1,
            width=14,
            font=("Segoe UI", 10),
        ).grid(row=0, column=1, sticky="w", padx=(8, 0))
        ttk.Label(time_fr, text="Ende (0 = bis Dateiende)").grid(row=1, column=0, sticky="w", pady=(4, 0))
        tk.Spinbox(
            time_fr,
            textvariable=self._t1,
            from_=0,
            to=1e9,
            increment=0.1,
            width=14,
            font=("Segoe UI", 10),
        ).grid(row=1, column=1, sticky="w", padx=(8, 0), pady=(4, 0))
        self._dur_lbl = ttk.Label(time_fr, text="", font=("Segoe UI", 9), wraplength=820)
        self._dur_lbl.grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))

        files = ttk.LabelFrame(outer, text="Dateien", padding=8)
        files.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        files.columnconfigure(1, weight=1)
        ttk.Label(files, text="Eingabe").grid(row=0, column=0, sticky="w")
        r0 = ttk.Frame(files)
        r0.grid(row=0, column=1, sticky="ew", pady=2)
        r0.columnconfigure(0, weight=1)
        ttk.Entry(r0, textvariable=self._in).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ttk.Button(r0, text="…", width=3, command=self._browse_in).grid(row=0, column=1)
        ttk.Label(files, text="Ausgabe").grid(row=1, column=0, sticky="w")
        r1 = ttk.Frame(files)
        r1.grid(row=1, column=1, sticky="ew", pady=2)
        r1.columnconfigure(0, weight=1)
        ttk.Entry(r1, textvariable=self._out).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ttk.Button(r1, text="…", width=3, command=self._browse_out).grid(row=0, column=1)

        vcap = ttk.LabelFrame(outer, text="Video (neuer Ton wird mit dem Bild zusammengefügt)", padding=8)
        vcap.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        vcap.columnconfigure(1, weight=1)
        ttk.Label(vcap, text="Ausgabe").grid(row=0, column=0, sticky="nw")
        self._combo_v = ttk.Combobox(
            vcap,
            state="readonly",
            width=50,
            values=[x[1] for x in VIDEO_CODEC_ITEMS],
        )
        self._combo_v.grid(row=0, column=1, sticky="ew", padx=(8, 4))
        self._combo_v.current(0)
        self._combo_v.bind("<<ComboboxSelected>>", self._on_vcodec_changed)
        ttk.Button(
            vcap,
            text="(i)",
            width=3,
            command=make_info_handler("Video-Ausgabe", HELP_VIDEO_CODEC),
        ).grid(row=0, column=2, sticky="e")
        ttk.Label(vcap, text="Bitrate (kb/s)").grid(row=1, column=0, sticky="w", pady=(8, 0))
        br_fr = ttk.Frame(vcap)
        br_fr.grid(row=1, column=1, sticky="w", padx=(8, 4), pady=(8, 0))
        self._v_br_spin = tk.Spinbox(
            br_fr,
            from_=500,
            to=50000,
            increment=200,
            textvariable=self._v_bitrate_kbps,
            width=10,
            font=("Segoe UI", 10),
        )
        self._v_br_spin.pack(side=tk.LEFT)
        ttk.Button(
            vcap,
            text="(i)",
            width=3,
            command=make_info_handler("Video-Bitrate", HELP_VIDEO_BITRATE),
        ).grid(row=1, column=2, sticky="e", pady=(8, 0))

        df_fr = ttk.LabelFrame(outer, text="DeepFilterNet", padding=8)
        df_fr.grid(row=5, column=0, sticky="ew", pady=(0, 8))
        ttk.Checkbutton(
            df_fr,
            text="DeepFilterNet für den Export verwenden",
            variable=self._use_df,
            command=self._sync_df_chain_ui,
        ).pack(anchor="w")
        self._cb_df_then_ffmpeg = ttk.Checkbutton(
            df_fr,
            text="Anschließend FFmpeg-Preset (Wind, Rauschen, Hall, Deesser, …)",
            variable=self._df_then_ffmpeg,
            state="disabled",
        )
        self._cb_df_then_ffmpeg.pack(anchor="w", padx=(18, 0))
        self._sync_df_chain_ui()

        opt = ttk.LabelFrame(
            outer,
            text="Audio reinigen (FFmpeg — nur wenn „FFmpeg-Preset“ nach DeepFilter aktiv)",
            padding=8,
        )
        opt.grid(row=6, column=0, sticky="ew", pady=(0, 8))
        opt.columnconfigure(1, weight=1)
        ttk.Label(opt, text="Preset").grid(row=0, column=0, sticky="nw", pady=(0, 4))
        pr = ttk.Frame(opt)
        pr.grid(row=0, column=1, sticky="w", padx=(8, 0), pady=(0, 4))
        for val, lab in (("low", "Low clean"), ("mid", "Mid clean"), ("high", "High clean")):
            ttk.Radiobutton(pr, text=lab, value=val, variable=self._preset).pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(opt, text="Fokus (optional)").grid(row=1, column=0, sticky="w", pady=(8, 0))
        ffr = ttk.Frame(opt)
        ffr.grid(row=1, column=1, sticky="w", padx=(8, 0), pady=(8, 0))
        ttk.Checkbutton(ffr, text="Echo / Hall", variable=self._focus_echo).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(ffr, text="Nebengeräusche", variable=self._focus_noise).pack(side=tk.LEFT)

        ttk.Label(opt, text="Lautstärke").grid(row=2, column=0, sticky="w", pady=(10, 2))
        bfr = ttk.Frame(opt)
        bfr.grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=(10, 2))
        bfr.columnconfigure(0, weight=1)
        ttk.Scale(bfr, from_=0, to=200, variable=self._boost_pct, command=lambda _v: self._sync_boost_lbl()).grid(
            row=0, column=0, sticky="ew", padx=(0, 8)
        )
        self._lbl_boost = ttk.Label(bfr, text="", width=10)
        self._lbl_boost.grid(row=0, column=1, sticky="e")
        self._sync_boost_lbl()

        bot = ttk.Frame(outer)
        bot.grid(row=7, column=0, sticky="ew", pady=(0, 8))
        ttk.Button(bot, text="Export (Video+Audio oder nur Audio)", command=self._start).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(bot, text="Abbrechen", command=self._cancel_export).pack(side=tk.LEFT, padx=(0, 8))

        log_fr = ttk.LabelFrame(outer, text="Protokoll", padding=4)
        log_fr.grid(row=8, column=0, sticky="nsew", pady=(0, 0))
        log_fr.rowconfigure(0, weight=1)
        log_fr.columnconfigure(0, weight=1)
        outer.rowconfigure(8, weight=1)
        self._log = scrolledtext.ScrolledText(log_fr, height=10, state="disabled", font=("Consolas", 9))
        self._log.grid(row=0, column=0, sticky="nsew")

    def _sync_boost_lbl(self) -> None:
        p = max(0.0, min(200.0, float(self._boost_pct.get())))
        self._lbl_boost.configure(text=f"{int(round(p))} %")

    def _logln(self, s: str) -> None:
        def go() -> None:
            self._log.configure(state="normal")
            self._log.insert("end", s)
            self._log.see("end")
            self._log.configure(state="disabled")

        self.root.after(0, go)

    def _on_drop(self, event: tk.Event) -> None:
        raw = (getattr(event, "data", "") or "").strip()
        paths = []
        try:
            paths = list(self.root.tk.splitlist(raw))
        except tk.TclError:
            paths = [raw.strip("{}")]
        if not paths:
            return
        self._load_file(paths[0])

    def _load_file(self, path: str) -> None:
        self._preview_stop()
        self._in.set(path)
        ip = Path(path)
        self._out.set(str(ip.with_name(f"{ip.stem}_clean_scene{ip.suffix}")))
        if self._ffprobe and Path(path).is_file():
            self._dur = probe_duration(self._ffprobe, path)
            self._t0.set(0.0)
            self._t1.set(0.0 if self._dur <= 0 else self._dur)
            self._update_dur_label()
        else:
            self._dur = 0.0
        self._sync_video_cap_ui()

    def _update_dur_label(self) -> None:
        self._dur_lbl.configure(text=f"Dauer: {self._dur:.1f}s — Ende 0 = bis Dateiende.")

    def _browse_in(self) -> None:
        p = filedialog.askopenfilename(
            title="Eingabedatei",
            filetypes=[
                ("Medien", "*.mp4 *.mkv *.mov *.webm *.avi *.m4a *.wav *.flac *.mp3"),
                ("Alle", "*.*"),
            ],
        )
        if p:
            self._load_file(p)

    def _browse_out(self) -> None:
        p = filedialog.asksaveasfilename(title="Ausgabedatei", defaultextension=".mp4")
        if p:
            self._out.set(p)

    def _preview_start(self) -> None:
        p = self._in.get().strip()
        if not p or not Path(p).is_file():
            messagebox.showwarning("Vorschau", "Bitte zuerst eine gültige Eingabedatei wählen.")
            return
        if not self._opencv_ok:
            messagebox.showinfo(
                "Vorschau",
                "opencv-python ist nicht installiert.\n\npip install opencv-python",
            )
            return

        def log(x: str) -> None:
            self._logln(x)

        mode = (self._pv_ffplay_mode.get() or "minwin").strip().lower()
        if mode not in ("minwin", "nodisp"):
            mode = "minwin"
        sdl = (self._pv_sdl_audio.get() or "auto").strip().lower()
        if sdl == "auto":
            sdl = ""
        ff = self._effective_ffplay() or ""
        ok = self._preview.start(
            p,
            self._player,
            self.root,
            log,
            audio_enabled=bool(self._pv_audio.get()),
            ffplay_executable=ff,
            ffplay_display_mode=mode,
            sdl_audiodriver=sdl,
        )
        if not ok:
            messagebox.showwarning("Vorschau", "Die Vorschau konnte nicht gestartet werden (siehe Protokoll).")

    def _preview_stop(self) -> None:
        self._preview.stop()

    def _mark_in(self) -> None:
        if not self._preview.running:
            messagebox.showinfo("Marke", "Vorschau ist nicht aktiv.")
            return
        t = self._preview.time_pos()
        if t is None:
            messagebox.showinfo("Marke", "Zeit konnte nicht gelesen werden.")
            return
        self._t0.set(max(0.0, t))
        self._logln(f"[Marke] Start = {t:.3f}s\n")

    def _mark_out(self) -> None:
        if not self._preview.running:
            messagebox.showinfo("Marke", "Vorschau ist nicht aktiv.")
            return
        t = self._preview.time_pos()
        if t is None:
            messagebox.showinfo("Marke", "Zeit konnte nicht gelesen werden.")
            return
        self._t1.set(max(0.0, t))
        self._logln(f"[Marke] Ende = {t:.3f}s\n")

    def _seek_ui(self) -> None:
        if not self._preview.running:
            return
        try:
            self._preview.seek(float(self._t0.get()))
        except (tk.TclError, ValueError, TypeError):
            pass

    def _sync_df_chain_ui(self) -> None:
        try:
            st = "normal" if self._use_df.get() else "disabled"
            self._cb_df_then_ffmpeg.configure(state=st)
        except tk.TclError:
            return
        if not self._use_df.get():
            self._df_then_ffmpeg.set(False)

    def _clean_params(self):
        return clean_params_from_simple(
            self._preset.get(),
            boost_db_from_percent(float(self._boost_pct.get())),
            focus_echo=bool(self._focus_echo.get()),
            focus_noise=bool(self._focus_noise.get()),
        )

    def _trim_args(self) -> tuple[float, float | None]:
        """Ganze Datei, wenn Start≈0 und Ende≈Dauer oder ungültig; sonst absoluter Schnitt."""
        dur = self._dur
        try:
            t0 = max(0.0, float(self._t0.get()))
            t1_raw = float(self._t1.get())
        except (tk.TclError, ValueError, TypeError):
            return 0.0, None
        if dur <= 0:
            if t0 <= 0.001 and t1_raw <= 0.001:
                return 0.0, None
            if t1_raw > t0 + 0.05:
                return t0, t1_raw
            if t0 > 0.001:
                return t0, None
            return 0.0, None
        if t0 <= 0.001 and (t1_raw <= 0.001 or t1_raw >= dur - 0.08):
            return 0.0, None
        if t1_raw <= 0.001:
            return t0, None
        if t1_raw <= t0 + 0.05:
            return 0.0, None
        return t0, min(t1_raw, dur)

    def _cancel_export(self) -> None:
        self._cancel.set()
        self._logln("[Benutzer] Abbruch angefordert.\n")

    def _start(self) -> None:
        if not self._ffmpeg or not self._ffprobe:
            messagebox.showerror("ffmpeg", "ffmpeg oder ffprobe nicht im PATH.")
            return
        inp = self._in.get().strip()
        out = self._out.get().strip()
        if not inp or not out:
            messagebox.showwarning("Eingabe", "Bitte Pfade setzen.")
            return
        if not Path(inp).is_file():
            messagebox.showwarning("Eingabe", "Eingabedatei existiert nicht.")
            return
        if not has_audio_stream(self._ffprobe, inp):
            messagebox.showwarning("Audio", "Kein Audiostream gefunden.")
            return
        if self._worker and self._worker.is_alive():
            messagebox.showinfo("Export", "Es läuft bereits ein Export.")
            return
        ts, te = self._trim_args()
        use_trim = (ts > 0.001) or (te is not None)
        vcodec = self._vcodec_id()
        _, forced_copy = effective_video_codec(vcodec, use_trim)
        br_v = int(self._v_bitrate_kbps.get())
        self._cancel.clear()

        def work() -> None:
            clean_path: str | None = None
            try:
                if forced_copy and vcodec == "copy":
                    self.root.after(
                        0,
                        lambda: self._logln(
                            "[Hinweis] Zeitlicher Schnitt: Video-„Stream kopieren“ ist unzuverlässig — "
                            "verwende H.264 für das Bild.\n"
                        ),
                    )
                if self._use_df.get():
                    if self._df_then_ffmpeg.get():
                        self.root.after(
                            0,
                            lambda: self._logln("[Modus] DeepFilterNet → danach FFmpeg-Preset\n"),
                        )
                    else:
                        self.root.after(
                            0,
                            lambda: self._logln("[Modus] DeepFilterNet (ohne FFmpeg-Preset-Kette)\n"),
                        )
                    fd, clean_path = tempfile.mkstemp(prefix="acc_df_", suffix=".wav")
                    os.close(fd)
                    assert self._ffmpeg is not None
                    run_deepfilter_pipeline(
                        self._ffmpeg,
                        inp,
                        clean_path,
                        trim_start=ts,
                        trim_end=te,
                        log=lambda m: self.root.after(0, lambda s=m: self._logln(s)),
                        cancel_event=self._cancel,
                    )
                    if self._cancel.is_set():
                        self.root.after(0, lambda: self._logln("\n[Abgebrochen]\n"))
                        return
                    assert self._ffmpeg is not None and self._ffprobe is not None
                    if nvenc_windows_two_step_active(vcodec, use_trim=use_trim) and has_video_stream(
                        self._ffprobe, inp
                    ):
                        rc = run_mux_nvenc_two_step_windows(
                            self._ffmpeg,
                            self._ffprobe,
                            inp,
                            clean_path,
                            out,
                            self._clean_params(),
                            trim_start=ts,
                            trim_end=te,
                            video_codec=vcodec,
                            video_bitrate_kbps=br_v,
                            apply_ffmpeg_audio_clean=bool(self._df_then_ffmpeg.get()),
                            log_line=lambda ln: self.root.after(0, lambda l=ln: self._logln(l)),
                            cancel_event=self._cancel,
                        )
                    else:
                        cmd = build_mux_external_wav_command(
                            self._ffmpeg,
                            self._ffprobe,
                            inp,
                            clean_path,
                            out,
                            self._clean_params(),
                            trim_start=ts,
                            trim_end=te,
                            video_codec=vcodec,
                            video_bitrate_kbps=br_v,
                            apply_ffmpeg_audio_clean=bool(self._df_then_ffmpeg.get()),
                        )
                        self.root.after(0, lambda c=cmd: self._logln("[Befehl] " + " ".join(c) + "\n"))
                        rc = run_ffmpeg(
                            cmd,
                            lambda ln: self.root.after(0, lambda l=ln: self._logln(l)),
                            self._cancel,
                        )
                elif nvenc_windows_two_step_active(vcodec, use_trim=use_trim) and has_video_stream(
                    self._ffprobe, inp
                ):
                    rc = run_export_nvenc_two_step_windows(
                        self._ffmpeg,
                        self._ffprobe,
                        inp,
                        out,
                        self._clean_params(),
                        trim_start=ts,
                        trim_end=te,
                        video_codec=vcodec,
                        video_bitrate_kbps=br_v,
                        log_line=lambda ln: self.root.after(0, lambda l=ln: self._logln(l)),
                        cancel_event=self._cancel,
                    )
                else:
                    cmd = build_export_command(
                        self._ffmpeg,
                        self._ffprobe,
                        inp,
                        out,
                        self._clean_params(),
                        trim_start=ts,
                        trim_end=te,
                        video_codec=vcodec,
                        video_bitrate_kbps=br_v,
                    )
                    self.root.after(0, lambda c=cmd: self._logln("[Befehl] " + " ".join(c) + "\n"))
                    rc = run_ffmpeg(
                        cmd,
                        lambda ln: self.root.after(0, lambda l=ln: self._logln(l)),
                        self._cancel,
                    )
                exp = expected_mux_duration_seconds(
                    self._ffprobe, inp, trim_start=ts, trim_end=te
                )
                rc, hint = adjust_export_returncode_if_output_ok(
                    rc, self._ffprobe, out, exp
                )
                if hint:
                    self.root.after(0, lambda h=hint: self._logln(h + "\n"))
                self.root.after(0, lambda r=rc: self._logln(f"\n[Fertig] Code {r}\n"))
            except InterruptedError:
                self.root.after(0, lambda: self._logln("\n[Abgebrochen]\n"))
            except Exception as e:
                self.root.after(0, lambda err=str(e): self._logln(f"[Fehler] {err}\n"))
            finally:
                if clean_path and os.path.isfile(clean_path):
                    try:
                        os.unlink(clean_path)
                    except OSError:
                        pass

        self._worker = threading.Thread(target=work, daemon=True)
        self._worker.start()

    def _on_close(self) -> None:
        self._cancel.set()
        self._preview_stop()
        self._save_preview_settings(silent=True)
        try:
            if self._geo_holder[0]:
                self.root.after_cancel(self._geo_holder[0])
        except (tk.TclError, ValueError):
            pass
        try:
            geo = self.root.winfo_geometry()
            if int(self.root.winfo_viewable()) == 1:
                self._cfg.write_text(
                    json.dumps({"geometry": geo}, indent=0),
                    encoding="utf-8",
                )
        except (OSError, tk.TclError, ValueError):
            pass
        self.root.destroy()


def main() -> None:
    if _HAS_DND:
        root = TkinterDnD.Tk()  # type: ignore[misc]
    else:
        root = tk.Tk()
    PlusShell(root)
    root.mainloop()


if __name__ == "__main__":
    main()
