# Audio Cleaner

Windows desktop tools to **extract, denoise, and re-mux audio** from video files using **FFmpeg**.

Two UIs in one folder:

| Launcher | Script | Notes |
|----------|--------|--------|
| `run_minimal.bat` | `audio_clean_minimal.py` | Simple tkinter UI, stdlib only |
| `run_plus.bat` | `audio_clean_plus.py` | More options; optional preview & drag-drop |

Optional **DeepFilterNet** denoise is supported when installed (`pip install deepfilternet` or bundled bridge). Without it, other FFmpeg audio filters still work.

## Requirements

- Windows
- Python 3.10+
- **ffmpeg** and **ffprobe** on `PATH`

## Install

```bat
install.bat
```

For the Plus UI with preview/drag-drop, answer **Y** when prompted (installs `opencv-python`, `tkinterdnd2`).

Window layout is stored in local `window_state*.json` files (ignored by git).

## License

This project is licensed under [MIT + NO CLAUDE (MITNC-1.0)](LICENSE). If you ship DeepFilter binaries, see `DeepFilterNet_LICENSE.txt` and `third_party/` for their separate terms.
