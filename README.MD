# Screen Recorder

A lightweight Windows desktop screen recorder built with Python. Capture one or more displays with synchronized microphone and system audio, pause and resume without splitting the recording, preview the selected display, and export to multiple video formats.

**No watermarks. No time limits.**

## Features

- **DXcam screen capture** using DXGI, with timestamped frames and a constant 30 FPS output timeline.
- **Multi-monitor support** with display selection.
- **Microphone recording**, **system audio recording** through Windows WASAPI loopback, or both.
- **Timestamp-based audio/video synchronization**. Paused time is excluded from the final timeline.
- **Pause and resume** without creating separate clips.
- **Microphone echo cancellation (AEC)** using WebRTC Audio Processing. Enabled by default; configurable in the application.
- **Live preview** of the selected display. Preview is hidden automatically while recording.
- **Quality presets:** 1080p, 720p, and 480p.
- **Output formats:** MP4 (H.264), MKV, MOV, AVI, TS, FLV, WEBM (VP9), and WMV.
- **Optional post-recording compression** to reduce output file size.
- **Recording status feedback** for recording, paused, finalizing, saving, compressing, and failures.
- **Failure handling and cleanup** for recording workers, FFmpeg processes, and temporary files.
- **Windows power protection** while recording to prevent automatic display-off and system sleep

## Download (Recommended)

You can use the prepared Windows standalone package without installing
Python or manually installing the project's Python dependencies.

1.  Open the [latest GitHub
    Release](https://github.com/raminkakvand748/screen-recorder/releases/latest).
2.  Download the standalone package from the release **Assets**. It is a
    folder-based distribution packaged for download, not a single-file
    executable.
3.  Extract the downloaded archive.
4.  Open the extracted application folder (the `.dist` folder/package).
5.  Run the `.exe` file inside that folder.

**Important:** Run the executable from inside the extracted folder. Keep
the other files and folders that came with the package in place; the
executable may need them to start correctly. Do not move only the `.exe`
to another location.

You do **not** need to install Python or run
`pip install -r requirements.txt` when using the standalone package.

> If you do not see a standalone package under the latest release's
> **Assets**, it has not been attached to that release yet.

## Alternative: Run from Python Source

Choose this option if you want to inspect, modify, or run the Python
source code instead of using the prepared standalone package.

### Requirements

- Windows 10 or Windows 11 (64-bit recommended)
- Python 3.13 x64 is the release build/test environment
- FFmpeg executable (`ffmpeg.exe`) beside `screen_recorder.py` or available on `PATH`
- Python packages listed in `requirements.txt`

### Installation

Clone or download this repository, open a terminal in the project
folder, and run:

``` bash
pip install -r requirements.txt
python screen_recorder.py
```

Place `ffmpeg.exe` in the project root, next to `screen_recorder.py`, or ensure `ffmpeg` is available on `PATH`.

## Building the Standalone Package

The standalone package is built with Nuitka. This section is for
developers preparing a release; regular users should follow the
**Download** instructions above.

Install Nuitka:

``` bash
pip install nuitka
```

Build command (adjust the FFmpeg path if needed):

``` bash
nuitka ^
  --mode=standalone ^
  --windows-icon-from-ico=icon.ico
  --enable-plugin=tk-inter ^
  --enable-plugin=numpy ^
  --windows-console-mode=disable ^
  --output-dir=build ^
  --output-filename=Screen_Recorder.exe ^
  --include-package=dxcam ^
  --include-package=winrt ^
  --include-package=soundcard ^
  --include-package=comtypes ^
  --include-package=pywebrtc_audio ^
  --include-package=cffi ^
  --include-package=PIL ^
  --include-package=mss ^
  --include-package=cv2 ^
  --include-package=_sounddevice_data ^
  --include-module=sounddevice ^
  --include-module=_cffi_backend ^
  --include-package-data=dxcam ^
  --include-package-data=winrt ^
  --include-package-data=soundcard ^
  --include-package-data=pywebrtc_audio ^
  --include-package-data=PIL ^
  --include-data-dir="C:\Users\User\AppData\Local\Programs\Python\Python313\Lib\site-packages\_sounddevice_data\portaudio-binaries=_sounddevice_data/portaudio-binaries" ^
  --include-data-files="path\to\your\ffmpeg.exe=ffmpeg.exe" ^
  Screen_Recorder.py
```
## Troubleshooting

- **FFmpeg not found:** put `ffmpeg.exe` beside the application executable or add FFmpeg to `PATH`.
- **No system audio:** check the selected Windows output device and ensure audio is actually playing through it.
- **No microphone audio:** check Windows microphone privacy permissions, the selected input device, and its availability in Windows Sound settings.
- **Display capture unavailable:** update the graphics driver and confirm the selected monitor is active.
- **Antivirus warning:** Nuitka-built executables can be unfamiliar to heuristic scanners. Only run builds downloaded from the project's official Releases page.

## AI Assistance

AI tools were used to assist with selected debugging, code review,
and documentation tasks. All final changes were reviewed and tested
by the author.

## Third-party software and licensing

- This project's source code is licensed under the MIT License (see `LICENSE`).
- FFmpeg is distributed separately as `ffmpeg.exe`. Its applicable license depends on the exact FFmpeg build and enabled codecs. The project's current bundled build includes `libx264` and is GPLv3; include the corresponding GPLv3 license and source-offer/source-compliance information with the release.
- `pywebrtc-audio` is licensed under Apache-2.0. See its upstream project for the license and notices.
- Other dependencies retain their respective upstream licenses. See their project pages and package metadata.

## Project

- Repository: https://github.com/raminkakvand748/screen-recorder
- Issues: https://github.com/raminkakvand748/screen-recorder/issues
- Releases: https://github.com/raminkakvand748/screen-recorder/releases

