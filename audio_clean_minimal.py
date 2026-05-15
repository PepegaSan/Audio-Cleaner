#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Audio aus Videos säubern — Minimalvariante: nur Stdlib + tkinter/ttk."""

from __future__ import annotations

import json
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

from audio_clean_core import (
    HELP_VIDEO_BITRATE,
    HELP_VIDEO_CODEC,
    VIDEO_CODEC_ITEMS,
    adjust_export_returncode_if_output_ok,
    boost_db_from_percent,
    build_export_command,
    clean_params_from_simple,
    expected_mux_duration_seconds,
    has_audio_stream,
    has_video_stream,
    nvenc_windows_two_step_active,
    probe_video_bitrate_kbps,
    run_export_nvenc_two_step_windows,
    run_ffmpeg,
    video_codec_needs_bitrate,
    which_ffprobe,
    which_ffmpeg,
)
from audio_clean_ui_common import (
    CONFIG_MINIMAL,
    apply_neutral_ttk,
    bind_geometry_save,
    make_info_handler,
    restore_window,
)

ROOT_DIR = Path(__file__).resolve().parent


class MinimalApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Audio säubern (minimal)")
        self.minsize(640, 480)

        self._ffmpeg = which_ffmpeg()
        self._ffprobe = which_ffprobe()

        self._in = tk.StringVar()
        self._out = tk.StringVar()
        self._preset = tk.StringVar(value="mid")
        self._focus_echo = tk.BooleanVar(value=False)
        self._focus_noise = tk.BooleanVar(value=False)
        # 100 % = Originalpegel; ~117 % ≈ +3 dB (wie früherer Standard)
        self._boost_pct = tk.DoubleVar(value=116.67)
        self._v_bitrate_kbps = tk.IntVar(value=4000)

        self._cancel = threading.Event()
        self._worker: threading.Thread | None = None
        self._geo_holder: list[str | None] = [None]
        self._cfg = ROOT_DIR / CONFIG_MINIMAL

        self._build()
        self._sync_video_ui()
        apply_neutral_ttk(self)
        restore_window(self, self._cfg)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        bind_geometry_save(self, self._cfg, self._geo_holder)

    def _build(self) -> None:
        outer = ttk.Frame(self, padding=10)
        outer.pack(fill=tk.BOTH, expand=True)
        outer.rowconfigure(4, weight=1)
        outer.columnconfigure(0, weight=1)

        top = ttk.LabelFrame(outer, text="Dateien", padding=8)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        top.columnconfigure(1, weight=1)

        ttk.Label(top, text="Eingabe (Video/Audio)").grid(row=0, column=0, sticky="w")
        row = ttk.Frame(top)
        row.grid(row=0, column=1, sticky="ew", pady=2)
        row.columnconfigure(0, weight=1)
        ttk.Entry(row, textvariable=self._in).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ttk.Button(row, text="…", width=3, command=self._browse_in).grid(row=0, column=1)

        ttk.Label(top, text="Ausgabe").grid(row=1, column=0, sticky="w")
        row2 = ttk.Frame(top)
        row2.grid(row=1, column=1, sticky="ew", pady=2)
        row2.columnconfigure(0, weight=1)
        ttk.Entry(row2, textvariable=self._out).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ttk.Button(row2, text="…", width=3, command=self._browse_out).grid(row=0, column=1)

        vcap = ttk.LabelFrame(outer, text="Video (nur bei Video-Eingabe)", padding=8)
        vcap.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        vcap.columnconfigure(1, weight=1)
        ttk.Label(vcap, text="Ausgabe").grid(row=0, column=0, sticky="nw")
        self._combo_v = ttk.Combobox(
            vcap,
            state="readonly",
            width=46,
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

        opt = ttk.LabelFrame(outer, text="Audio reinigen", padding=8)
        opt.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        opt.columnconfigure(1, weight=1)

        ttk.Label(opt, text="Preset").grid(row=0, column=0, sticky="nw", pady=(0, 4))
        pr = ttk.Frame(opt)
        pr.grid(row=0, column=1, sticky="w", padx=(8, 0), pady=(0, 4))
        for i, (val, lab) in enumerate(
            (("low", "Low clean"), ("mid", "Mid clean"), ("high", "High clean"))
        ):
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
        bot.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        ttk.Button(bot, text="Export starten", command=self._start).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(bot, text="Abbrechen", command=self._cancel_export).pack(side=tk.LEFT, padx=(0, 8))

        log_fr = ttk.LabelFrame(outer, text="Protokoll", padding=4)
        log_fr.grid(row=4, column=0, sticky="nsew")
        log_fr.rowconfigure(0, weight=1)
        log_fr.columnconfigure(0, weight=1)
        self._log = scrolledtext.ScrolledText(log_fr, height=14, state="disabled", font=("Consolas", 9))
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

        self.after(0, go)

    def _browse_in(self) -> None:
        p = filedialog.askopenfilename(
            title="Eingabedatei",
            filetypes=[
                ("Medien", "*.mp4 *.mkv *.mov *.webm *.avi *.m4a *.wav *.flac *.mp3"),
                ("Alle", "*.*"),
            ],
        )
        if p:
            self._in.set(p)
            ip = Path(p)
            self._out.set(str(ip.with_name(f"{ip.stem}_audio_clean{ip.suffix}")))
            self._sync_video_ui()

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

    def _sync_video_ui(self) -> None:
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

    def _browse_out(self) -> None:
        p = filedialog.asksaveasfilename(title="Ausgabedatei", defaultextension=".mp4")
        if p:
            self._out.set(p)

    def _clean_params(self):
        return clean_params_from_simple(
            self._preset.get(),
            boost_db_from_percent(float(self._boost_pct.get())),
            focus_echo=bool(self._focus_echo.get()),
            focus_noise=bool(self._focus_noise.get()),
        )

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
            messagebox.showwarning("Eingabe", "Bitte Eingabe- und Ausgabepfad setzen.")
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
        self._cancel.clear()

        def work() -> None:
            try:
                vcodec = self._vcodec_id()
                use_trim = False
                if nvenc_windows_two_step_active(vcodec, use_trim=use_trim) and has_video_stream(
                    self._ffprobe, inp
                ):
                    rc = run_export_nvenc_two_step_windows(
                        self._ffmpeg,
                        self._ffprobe,
                        inp,
                        out,
                        self._clean_params(),
                        trim_start=0.0,
                        trim_end=None,
                        video_codec=vcodec,
                        video_bitrate_kbps=int(self._v_bitrate_kbps.get()),
                        log_line=lambda ln: self.after(0, lambda l=ln: self._logln(l)),
                        cancel_event=self._cancel,
                    )
                else:
                    cmd = build_export_command(
                        self._ffmpeg,
                        self._ffprobe,
                        inp,
                        out,
                        self._clean_params(),
                        trim_start=0.0,
                        trim_end=None,
                        video_codec=vcodec,
                        video_bitrate_kbps=int(self._v_bitrate_kbps.get()),
                    )
                    self.after(0, lambda c=cmd: self._logln("[Befehl] " + " ".join(c) + "\n"))
                    rc = run_ffmpeg(
                        cmd, lambda ln: self.after(0, lambda l=ln: self._logln(l)), self._cancel
                    )
                exp = expected_mux_duration_seconds(
                    self._ffprobe, inp, trim_start=0.0, trim_end=None
                )
                rc, hint = adjust_export_returncode_if_output_ok(
                    rc, self._ffprobe, out, exp
                )
                if hint:
                    self.after(0, lambda h=hint: self._logln(h + "\n"))
                self.after(0, lambda r=rc: self._logln(f"\n[Fertig] Code {r}\n"))
            except Exception as e:
                self.after(0, lambda: self._logln(f"[Fehler] {e}\n"))

        self._worker = threading.Thread(target=work, daemon=True)
        self._worker.start()

    def _on_close(self) -> None:
        self._cancel.set()
        try:
            if self._geo_holder[0]:
                self.after_cancel(self._geo_holder[0])
        except (tk.TclError, ValueError):
            pass
        try:
            geo = self.winfo_geometry()
            if int(self.winfo_viewable()) == 1:
                self._cfg.write_text(
                    json.dumps({"geometry": geo}, indent=0),
                    encoding="utf-8",
                )
        except (OSError, tk.TclError, ValueError):
            pass
        self.destroy()


def main() -> None:
    MinimalApp().mainloop()


if __name__ == "__main__":
    main()
