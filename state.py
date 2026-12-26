"""Shared global state for the screen recorder.

Every mutable global that is shared between threads or modules lives here,
so the other modules reach it via ``import state`` and ``state.<name>``.
"""
import os
import ctypes
import threading
import queue

if os.name == "nt":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

capture_width, capture_height = 1920, 1080
output_width,  output_height  = 1920, 1080
fps = 30.00
fps_output = 30.00
monitor = {"top": 0, "left": 0, "width": capture_width, "height": capture_height}
format = ""
DEFAULT_SAMPLE_RATE = 44100
SAMPLE_RATE = DEFAULT_SAMPLE_RATE
CHANNELS    = 2
DTYPE       = "int16"
mic_frames = []
loop_frames = []
audio_lock = threading.Lock()
mic_clock_offset = None
recording_epoch = None
pause_intervals = []
microphone_devices = []
selected_mic_idx = None
selected_mic_key = None
default_mic_idx = None
selected_loopback_idx = None
audio_mode = "mic+system"
filename        = ""
Frames          = queue.Queue(maxsize=4)
capture_finished = threading.Event()
capture_duration = 0.0
stop_event      = threading.Event()
pause_event = threading.Event()
pause_accum = 0.0
pause_mark = None
pause_lock = threading.Lock()
audio_started = threading.Event()
capture_ready = threading.Event()
capture_initialized = threading.Event()
capture_paused = threading.Event()
capture_paused.set()
system_ready = threading.Event()
system_audio_interrupted = threading.Event()
system_audio_discontinuity = threading.Event()
mic_audio_interrupted = threading.Event()
microphone_inventory_dirty = threading.Event()
audio_failed = threading.Event()
MICROPHONE_RECONNECT_CHECK_INTERVAL = 0.25
MICROPHONE_DEVICE_ENUMERATION_INTERVAL = 1.0
MICROPHONE_RECONNECT_STABLE_SECONDS = 0.50
MICROPHONE_RECONNECT_RETRY_SECONDS = 1.0
_last_microphone_enumeration_error = 0.0
SYSTEM_AUDIO_RECONNECT_TIMEOUT = 5.0
SYSTEM_AUDIO_RECONNECT_INTERVAL = 0.25
encoder_failed = threading.Event()
capture_failed = threading.Event()
monitor_lost_event = threading.Event()
monitor_loss_save_cancelled = threading.Event()
session_thread  = None
recording       = False
recording_finishing = False
preview_was_on      = False
save_requested  = False
discard_requested = False
dropped_frames  = 0
captured_frames = 0
encoded_frames  = 0
compress_final = False
aec_final = False
aec_failure = None   # set by _write_mixed_audio_wav when AEC could not run;
                     # surfaced in the final "Saved" status by session.py
quality_final = "Native"
_close_when_session_done = False
_ui_sync_done = True
_session_cleanup_incomplete = False
_active_mic_spool = None
_active_loop_spool = None
_native_microphone_signature = None