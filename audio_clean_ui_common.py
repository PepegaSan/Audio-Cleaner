# -*- coding: utf-8 -*-
"""Gemeinsame ttk-Helfer — neutrales Erscheinungsbild (kein Dark/Light-Umschalten)."""

from __future__ import annotations

import json
import re
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

CONFIG_MINIMAL = "window_state_minimal.json"
CONFIG_PLUS = "window_state_plus.json"
MIN_W, MIN_H = 640, 480
SAVE_DEBOUNCE_MS = 450


def make_info_handler(title: str, body: str):
    """Rückgabe: Callable für einen kleinen „(i)“-Button (messagebox)."""

    def _show() -> None:
        messagebox.showinfo(title, body.strip())

    return _show


def apply_neutral_ttk(root: tk.Misc) -> None:
    """Systemnahes ttk: kein eigenes Dark/Light, nur Standard-Themes."""
    style = ttk.Style(root)
    if sys.platform.startswith("win"):
        try:
            style.theme_use("vista")
        except tk.TclError:
            style.theme_use("clam")
    else:
        style.theme_use("clam")


def geometry_valid(geo: str, vrx: int, vry: int, vrw: int, vrh: int) -> bool:
    m = re.match(r"^(\d+)x(\d+)([+-]\d+)([+-]\d+)$", geo.replace(" ", ""))
    if not m:
        return False
    w, h = int(m.group(1)), int(m.group(2))
    if w < MIN_W or h < MIN_H:
        return False
    x, y = int(m.group(3)), int(m.group(4))
    if x + w < vrx + 40 or x > vrx + vrw - 40:
        return False
    if y + h < vry + 40 or y > vry + vrh - 40:
        return False
    return True


def restore_window(tk_root: tk.Tk, config_path: Path) -> None:
    data: dict = {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    geo = (data.get("geometry") or "").strip()
    placed = False
    try:
        tk_root.update_idletasks()
        vrx, vry = tk_root.winfo_vrootx(), tk_root.winfo_vrooty()
        vrw, vrh = tk_root.winfo_vrootwidth(), tk_root.winfo_vrootheight()
        if geo and geometry_valid(geo, vrx, vry, vrw, vrh):
            tk_root.geometry(geo)
            placed = True
    except (ValueError, tk.TclError):
        pass
    if not placed:
        sw, sh = tk_root.winfo_screenwidth(), tk_root.winfo_screenheight()
        w, h = 880, 640
        x = max((sw - w) // 2, 0)
        y = max((sh - h) // 2, 0)
        tk_root.geometry(f"{w}x{h}+{x}+{y}")


def bind_geometry_save(
    tk_root: tk.Tk,
    config_path: Path,
    holder: list[str | None],
) -> None:
    def on_cfg(_event: tk.Event) -> None:  # type: ignore[name-defined]
        if holder[0]:
            tk_root.after_cancel(holder[0])
        holder[0] = tk_root.after(SAVE_DEBOUNCE_MS, save)

    def save() -> None:
        holder[0] = None
        try:
            if int(tk_root.winfo_viewable()) != 1:
                return
            geo = tk_root.winfo_geometry()
            config_path.write_text(
                json.dumps({"geometry": geo}, indent=0),
                encoding="utf-8",
            )
        except (tk.TclError, OSError, ValueError):
            pass

    tk_root.bind("<Configure>", on_cfg)
