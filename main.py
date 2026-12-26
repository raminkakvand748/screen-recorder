"""Screen Recorder — application entry point.

The application is split into small modules, each in its own file:

* ``state.py``       — shared global state (events, counters, settings)
* ``audio_spool.py`` — disk-backed chunk spool for the audio threads
* ``preview.py``     — live screen preview loop and DXcam helpers
* ``temp_files.py``  — temporary recording file tracking/cleanup
* ``ffmpeg.py``      — ffmpeg lookup and record/compress command builders
* ``monitors.py``    — monitor enumeration and detection
* ``capture.py``     — screen capture and video encoding threads
* ``audio.py``       — microphone/system audio recording, timing, mixing
* ``session.py``     — recording session orchestration and saving
* ``ui.py``          — tkinter window, widgets, and callbacks

This file imports the modules, prepares the initial audio device state,
and starts the UI — but only when run as a script, so importing it (or
any module) has no startup side effects.
"""
import os
import sys


def _bootstrap():
    if os.name == "nt":
        # soundcard initializes COM on the main thread as multithreaded at
        # import time; comtypes (imported by dxcam) defaults to STA and
        # would fail with RPC_E_CHANGED_MODE if it imports after soundcard.
        # Use the same concurrency model for both. This must run before the
        # imports below.
        sys.coinit_flags = 0  # COINIT_MULTITHREADED

    import audio
    import state

    # Initial device enumeration (was module level in the single-file
    # version).
    audio.enumerate_audio_devices()
    state._native_microphone_signature = audio._get_native_microphone_signature()

    import ui

    ui.main()


if __name__ == "__main__":
    _bootstrap()