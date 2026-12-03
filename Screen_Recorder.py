"""
Screen Recorder
===============
A Windows desktop screen recorder with multi-monitor DXcam recording,
MSS live preview, selectable microphone/system audio, timestamp-based
audio/video synchronization, pause/resume, and optional compression.

Architecture overview
---------------------
The application is split across several threads coordinated with
`threading.Event` flags:

    main thread (Tk)  – runs the GUI and dispatches queued UI callbacks
    session thread    – owns one recording lifecycle (start → stop → save)
    capture thread    – captures screen frames with DXcam and timestamps them;
                         MSS is used to enumerate monitors and read geometry
    encode thread     – converts timestamped frames into a constant 30 FPS
                         stream and pipes raw BGR data into FFmpeg
    audio thread      – records microphone audio with `sounddevice` and/or
                         system audio through WASAPI loopback (`soundcard`)
    preview thread    – captures the selected monitor with MSS for the
                         live preview; DXcam is reserved for recording

Frame and audio flow:
    capture → (frame, active timestamp) queue → encode → FFmpeg → temp video
    microphone ───────────────────────────────────────────────→ temp WAV
    WASAPI loopback ──────────────────────────────────────────→ temp WAV
    stop → mux audio/video, or optionally re-encode for extra compression

Synchronization:
    Rawvideo sent through FFmpeg's stdin has no per-frame timestamps. The
    capture thread therefore attaches elapsed active-recording time to each
    frame. The encoder uses those timestamps to place frames on a constant
    30 FPS timeline, repeating the previous image when capture runs below
    the output rate. Paused time is excluded from the timestamps and final
    video duration, preventing capture-rate variation from accumulating as
    audio/video drift.

Thread safety:
    Tkinter is not thread-safe. Worker threads send UI work through
    `ui_post()`, and the main thread executes queued callbacks. Shared audio
    buffers, preview frames, and preview-camera access use locks.
"""

import sys, traceback
import cv2
print("-> cv2", flush=True)
import mss
print("-> mss", flush=True) 
import numpy as np
print("-> numpy", flush=True) 
import threading
print("-> threading", flush=True)
import queue
print("-> queue", flush=True)
import time
print("-> time", flush=True)
import sounddevice
print("-> sounddevice", flush=True)
import soundcard as sc
print("-> soundcard", flush=True)
import wave
print("-> wave", flush=True)
import subprocess
print("-> subprocess", flush=True)
from pywebrtc_audio import AudioProcessor
print("-> audioProcessor", flush=True)
import warnings
print("->warnings", flush=True)
import ctypes
import os
import re
import shutil
import tempfile
import atexit

if os.name == "nt":
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
    except Exception:
        pass

# --------------------------------------------------------------------------
# Windows power management
# --------------------------------------------------------------------------

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


def _set_recording_power_state(enabled):
    """Prevent automatic display-off and system sleep during recording."""

    if os.name != "nt":
        return

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    set_execution_state = kernel32.SetThreadExecutionState

    set_execution_state.argtypes = [ctypes.c_uint]
    set_execution_state.restype = ctypes.c_uint

    flags = ES_CONTINUOUS

    if enabled:
        flags |= ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED

    result = set_execution_state(flags)

    if result == 0:
        raise ctypes.WinError(ctypes.get_last_error())

# --------------------------------------------------------------------------
# Video settings
# --------------------------------------------------------------------------
capture_width, capture_height = 1920, 1080 #fallback, overridden in session()
output_width,  output_height  = 1920, 1080
fps = 30.00
fps_output = 30.00
monitor = {"top": 0, "left": 0, "width": capture_width, "height": capture_height}
format = ""          # ".mp4" or ".avi", set by UI

# --------------------------------------------------------------------------
# Audio settings
# --------------------------------------------------------------------------
DEFAULT_SAMPLE_RATE = 44100
SAMPLE_RATE = DEFAULT_SAMPLE_RATE
CHANNELS    = 2
DTYPE       = "int16"
# Each item: (perf_counter_time_of_first_sample, audio_chunk)
mic_frames = []
loop_frames = []
audio_lock = threading.Lock()

# Maps PortAudio stream time to time.perf_counter().
mic_clock_offset = None

# Host-clock time of the first captured video frame.
recording_epoch = None

# Completed pause intervals: [(pause_start, pause_end), ...]
pause_intervals = []

microphone_devices = []          # [(device_index, label, stable_key), ...]
selected_mic_idx = None          # Current PortAudio index; may change after hot-plug
selected_mic_key = None          # Stable selected-device identity (host API, device name)
default_mic_idx = None
_microphone_sample_rates = {}   # Last working sample rate, keyed by selected_mic_key
selected_loopback_idx = None     # device index for system-audio loopback (None = unavailable)
audio_mode = "mic+system"        # "mic" | "system" | "mic+system"

# --------------------------------------------------------------------------
# Shared state between threads
# --------------------------------------------------------------------------
filename        = ""
# The bounded queue limits memory use; each item carries its active-time timestamp.
Frames          = queue.Queue(maxsize=4)  # items are (frame, active_time_seconds)
# The encoder drains queued frames until capture has finished.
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
capture_paused.set()  # Safe until the capture thread starts producing frames.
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
aec_final = False  # Preserve the previous default: AEC disabled.
quality_final = "Native"

_close_when_session_done = False
_ui_sync_done = True

# Prevent another recording if emergency cleanup cannot stop every worker.
_session_cleanup_incomplete = False
_active_mic_spool = None
_active_loop_spool = None

class AudioChunkSpool:
    """Write timestamped audio chunks to disk using a bounded queue."""

    def __init__(self, path, label, max_pending=512):
        self.path = path
        self.label = label
        self.chunks = []  # (timestamp, file_offset_frames, frame_count)

        self._queue = queue.Queue(maxsize=max_pending)
        self._state_lock = threading.Lock()
        self._closed = False
        self._sentinel_sent = False
        self._error = None
        self._overflow_reported = False

        self._file = open(path, "wb")

        self._thread = threading.Thread(
            target=self._writer,
            name=f"{label} audio disk writer",
            daemon=True
        )
        self._thread.start()

    def append(self, item):
        """Queue one audio chunk without waiting for disk I/O."""

        timestamp, data = item

        with self._state_lock:
            if self._closed or self._error is not None:
                return False

            try:
                data = np.asarray(data)

                if data.ndim == 1:
                    data = data.reshape(-1, 1)

                if data.shape[1] == 1:
                    data = np.repeat(data, CHANNELS, axis=1)
                elif data.shape[1] > CHANNELS:
                    data = data[:, :CHANNELS]

                data = np.ascontiguousarray(data, dtype="<i2")

                if not len(data):
                    return True

                self._queue.put_nowait((float(timestamp), data))
                return True

            except queue.Full:
                audio_failed.set()

                if not self._overflow_reported:
                    print(
                        f"{self.label} audio disk queue is full. "
                        "Some audio chunks may be lost.",
                        flush=True
                    )
                    self._overflow_reported = True

                return False

            except Exception as e:
                audio_failed.set()
                print(
                    f"{self.label} audio queue error: {e}",
                    flush=True
                )
                return False

    def _writer(self):
        """Write queued chunks sequentially to the raw audio file."""

        try:
            while True:
                item = self._queue.get()

                if item is None:
                    break

                timestamp, data = item

                offset_frames = (
                    self._file.tell() // (CHANNELS * 2)
                )

                self._file.write(data.tobytes(order="C"))

                self.chunks.append((
                    timestamp,
                    offset_frames,
                    len(data)
                ))

        except Exception as e:
            self._error = e
            audio_failed.set()

            print(
                f"{self.label} audio disk writer failed: {e}",
                flush=True
            )

        finally:
            try:
                self._file.flush()
                self._file.close()
            except Exception as e:
                self._error = self._error or e
                audio_failed.set()

                print(
                    f"{self.label} audio file close failed: {e}",
                    flush=True
                )

    def close(self, timeout=10.0):
        """Stop the writer after all queued chunks have been written."""

        deadline = time.monotonic() + timeout

        while self._thread.is_alive():

            remaining = deadline - time.monotonic()

            if remaining <= 0:
                break

            with self._state_lock:
                self._closed = True

                if self._sentinel_sent:
                    break

                try:
                    self._queue.put(
                        None,
                        timeout=min(0.1, remaining)
                    )
                    self._sentinel_sent = True
                    break

                except queue.Full:
                    continue

        remaining = max(0.0, deadline - time.monotonic())
        self._thread.join(timeout=remaining)

        if self._thread.is_alive():
            audio_failed.set()
            print(
                f"{self.label} audio disk writer did not stop.",
                flush=True
            )
            return False

        return self._error is None

    def cleanup(self):
        """Close the writer and remove its temporary raw file."""

        if not self.close():
            return False

        try:
            if os.path.isfile(self.path):
                os.remove(self.path)
            return True

        except OSError as e:
            print(
                f"{self.label} audio temporary-file cleanup failed: {e}",
                flush=True
            )
            return False

# --------------------------------------------------------------------------
# Live preview (MSS-based, independent of DXcam recording capture)
# --------------------------------------------------------------------------
import dxcam
from PIL import Image, ImageTk

print("DXcam version:", getattr(dxcam, "__version__", "not exposed"))
print("DXcam outputs at startup:")

try:
    print(dxcam.output_info(), flush=True)
except Exception as e:
    print(f"Could not read DXcam outputs: {e}", flush=True)

preview_enabled     = threading.Event()
preview_thread      = None
preview_frame       = None            # latest BGR numpy frame
preview_frame_lock  = threading.Lock()

preview_cameras      = {}             # dict: (device_idx, output_idx) -> camera
preview_camera_lock  = threading.Lock()

# MSS monitor indices are 1-based. DXcam adapter/output indexes are
# resolved separately from desktop coordinates when recording starts.
selected_monitor_idx = 1

PREVIEW_W, PREVIEW_H = 700, 340
WINDOW_W             = 930
WINDOW_H_BASE        = 440
WINDOW_H_PREVIEW     = WINDOW_H_BASE + PREVIEW_H + 20

def preview_loop():
    """Capture the selected monitor with MSS for the live GUI preview.

    Recording uses DXcam separately. Keeping preview on MSS also means
    preview capture does not share or compete for the recording camera.
    """

    global preview_frame, selected_monitor_idx

    sct = None
    last_monitor_check = 0.0
    last_monitor_signature = None
    active_monitor_idx = None

    try:
        sct = mss.MSS()

        while preview_enabled.is_set():

            # Check for connected/disconnected monitors every 0.5 seconds.
            now = time.monotonic()

            if now - last_monitor_check >= 0.5:

                try:
                    monitor_entries = _list_monitors()

                except Exception as e:
                    print(
                        f"Preview: monitor enumeration failed: {e}",
                        flush=True
                    )
                    last_monitor_check = now
                    time.sleep(0.1)
                    continue

                connected_indices = [
                    i for i, _ in monitor_entries
                ]

                monitor_signature = tuple(
                    (
                        i,
                        m["left"],
                        m["top"],
                        m["width"],
                        m["height"]
                    )
                    for i, m in monitor_entries
                )

                topology_changed = (
                    monitor_signature != last_monitor_signature
                )

                if topology_changed:
                    last_monitor_signature = monitor_signature

                    # MSS caches monitor information when it is created.
                    # Recreate it after a display configuration change.
                    new_sct = mss.MSS()
                    old_sct = sct
                    sct = new_sct

                    try:
                        old_sct.close()
                    except Exception:
                        pass

                    active_monitor_idx = None

                    with preview_frame_lock:
                        preview_frame = None

                    print(
                        "Preview: monitor configuration changed.",
                        flush=True
                    )

                if not connected_indices:
                    with preview_frame_lock:
                        preview_frame = None

                    last_monitor_check = now
                    time.sleep(0.1)
                    continue

                # If the selected monitor disappeared, use the first
                # currently available physical monitor.
                if selected_monitor_idx not in connected_indices:

                    old_index = selected_monitor_idx
                    selected_monitor_idx = connected_indices[0]

                    active_monitor_idx = None

                    print(
                        f"Preview: monitor {old_index} disconnected. "
                        f"Switching to monitor {selected_monitor_idx}.",
                        flush=True
                    )

                    with preview_frame_lock:
                        preview_frame = None

                    ui_post(_refresh_monitor_dropdown)

                elif topology_changed:
                    # Refresh the menu for newly connected monitors too.
                    ui_post(_refresh_monitor_dropdown)

                last_monitor_check = now

            if not (1 <= selected_monitor_idx < len(sct.monitors)):
                last_monitor_check = 0.0
                time.sleep(0.05)
                continue

            current_monitor_idx = selected_monitor_idx
            monitor_info = sct.monitors[current_monitor_idx]

            try:
                screenshot = sct.grab(monitor_info)

            except Exception as e:
                print(
                    f"Preview: capture temporarily unavailable: {e}",
                    flush=True
                )

                # Recheck the monitor configuration immediately.
                last_monitor_check = 0.0
                time.sleep(0.1)
                continue

            if not preview_enabled.is_set():
                break

            # Ignore a frame if the selection changed during capture.
            if current_monitor_idx != selected_monitor_idx:
                continue

            # MSS supplies BGRA data. DXcam and OpenCV use BGR here.
            frame = np.frombuffer(
                screenshot.bgra,
                dtype=np.uint8
            ).reshape(
                screenshot.height,
                screenshot.width,
                4
            )[:, :, :3]

            small = cv2.resize(
                frame,
                (PREVIEW_W, PREVIEW_H),
                interpolation=cv2.INTER_AREA
            )

            with preview_frame_lock:
                preview_frame = small

            if active_monitor_idx != current_monitor_idx:
                print(
                    f"Preview: capturing monitor {current_monitor_idx} "
                    "using MSS.",
                    flush=True
                )
                active_monitor_idx = current_monitor_idx

            time.sleep(1.0 / 30.0)

    except Exception as e:
        print(f"Preview failed: {e}", flush=True)
        preview_enabled.clear()

        ui_post(lambda: (
            preview_container.pack_forget(),
            window.geometry(f"{WINDOW_W}x{WINDOW_H_BASE}")
        ))

    finally:
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass


def toggle_preview():
    """Start or stop the preview and adjust the window height.

    Preview is disabled during recording because the preview window could
    otherwise be included in the screen capture.
    """
    global preview_thread, preview_frame

    # Called internally by start_record() (before recording=True) to hide
    # the preview, and by _ui_sync_after_session() (after recording=False)
    # to restore it. In both cases recording is False, so the guard below
    # only blocks the user clicking 👁 while a session is active — which
    # is exactly what we want: the preview would otherwise land in the
    # recording because capture() grabs the whole screen.
    if recording or recording_finishing:
        return

    if preview_enabled.is_set():
        preview_enabled.clear()
        if preview_thread is not None and preview_thread.is_alive():
            preview_thread.join(timeout=10.0)
        with preview_frame_lock:
            preview_frame = None
        preview_container.pack_forget()
        window.geometry(f"{WINDOW_W}x{WINDOW_H_BASE}")
        return

    if preview_thread is not None and preview_thread.is_alive():
        return
    
    preview_container.pack(side=tkinter.TOP, padx=22, pady=(0, 14))
    window.geometry(f"{WINDOW_W}x{WINDOW_H_PREVIEW}")
    preview_enabled.set()
    preview_thread = threading.Thread(target=preview_loop, daemon=True)
    preview_thread.start()


def _get_dxcam_target_for_monitor(monitor_info):
    """Resolve an MSS monitor to one DXcam adapter/output pair.

    MSS and DXcam enumerate displays independently. Match the selected
    monitor's absolute desktop rectangle against DXcam's output descriptors;
    never infer DXcam indexes from the MSS monitor number.

    DXcam 0.3.0 does not expose structured desktop rectangles through its
    public output_info() string, so this isolated adapter uses its 0.3.0
    factory inventory. If that inventory is unavailable or the match is not
    unique, fail safely instead of capturing a different display.
    """
    try:
        left = int(monitor_info["left"])
        top = int(monitor_info["top"])
        width = int(monitor_info["width"])
        height = int(monitor_info["height"])
    except (KeyError, TypeError, ValueError) as e:
        raise RuntimeError(
            "The selected monitor does not have valid desktop geometry."
        ) from e

    if width <= 0 or height <= 0:
        raise RuntimeError(
            "The selected monitor has invalid dimensions: "
            f"{width}x{height}."
        )

    expected_rect = (
        left,
        top,
        left + width,
        top + height,
    )

    # DXcam's public output_info() is only formatted text and does not expose
    # desktop positions. Its 0.3.0 Output descriptors do, via desc.
    factory = getattr(dxcam, "__factory", None)
    outputs_by_device = getattr(factory, "outputs", None)

    if outputs_by_device is None:
        raise RuntimeError(
            "This DXcam version does not expose the structured output "
            "inventory needed to identify the selected monitor safely. "
            "No fallback monitor will be selected."
        )

    matches = []
    inspection_errors = []

    for device_idx, outputs in enumerate(outputs_by_device):
        for output_idx, output in enumerate(outputs):
            try:
                # Output descriptors are populated when DXcam builds its
                # inventory and are rebuilt by _refresh_dxcam_inventory().
                # Read the cached descriptor here; do not make COM calls for
                # every adapter/output from the recording worker thread.
                desc = output.desc
                rect = desc.DesktopCoordinates

                # Ignore outputs which are not currently attached to the
                # Windows desktop, when DXcam provides that descriptor flag.
                if not getattr(desc, "AttachedToDesktop", True):
                    continue

                actual_rect = (
                    int(rect.left),
                    int(rect.top),
                    int(rect.right),
                    int(rect.bottom),
                )

            except Exception as e:
                inspection_errors.append(
                    f"Device[{device_idx}] Output[{output_idx}]: {e}"
                )
                continue

            if actual_rect == expected_rect:
                matches.append((device_idx, output_idx))

    if len(matches) == 1:
        device_idx, output_idx = matches[0]
        print(
            "Selected monitor matched to "
            f"DXcam Device[{device_idx}] Output[{output_idx}].",
            flush=True
        )
        return device_idx, output_idx

    if len(matches) > 1:
        raise RuntimeError(
            "More than one DXcam output matches the selected monitor "
            f"geometry {expected_rect}: {matches}. "
            "The recorder will not guess which output to capture."
        )

    details = ""
    if inspection_errors:
        details = " Output inspection errors: " + "; ".join(inspection_errors[:3])

    raise RuntimeError(
        "Could not find a DXcam output matching the selected monitor "
        f"geometry {expected_rect}. The display may be unavailable or "
        "not exposed by DXcam. No other monitor will be captured."
        + details
    )


def _get_preview_camera(device_idx, output_idx):
    """Return the cached DXcam camera for one adapter/output pair."""
    global preview_cameras

    camera_key = (int(device_idx), int(output_idx))

    with preview_camera_lock:
        if camera_key not in preview_cameras:
            try:
                preview_cameras[camera_key] = dxcam.create(
                    device_idx=camera_key[0],
                    output_idx=camera_key[1],
                    output_color="BGR",
                    backend="winrt",
                )
            except Exception as e:
                print(
                    "dxcam: failed to create camera for "
                    f"Device[{camera_key[0]}] Output[{camera_key[1]}]: {e}",
                    flush=True
                )
                return None

        return preview_cameras[camera_key]

def _refresh_dxcam_inventory():
    """Re-enumerate DXcam devices and outputs after a display change.

    DXcam 0.3.0 has no public structured-inventory refresh method; the
    version-specific factory reinitialization is isolated here.
    """

    global _session_cleanup_incomplete

    if recording or recording_finishing:
        print(
            "DXcam refresh skipped: recording is active.",
            flush=True
        )
        return False

    if _session_cleanup_incomplete:
        print(
            "DXcam refresh skipped: previous cleanup was incomplete. "
            "Restart required.",
            flush=True
        )
        return False

    with preview_camera_lock:

        # Release previously cached cameras before rebuilding the
        # DXcam device/output inventory.
        old_cameras = list(preview_cameras.values())

        for camera in old_cameras:
            try:
                if not camera.is_released:
                    camera.release()

            except Exception as e:
                _session_cleanup_incomplete = True

                print(
                    f"DXcam camera release failed: {e}",
                    flush=True
                )
                print(
                    "DXcam refresh aborted. Restart required.",
                    flush=True
                )
                return False

        preview_cameras.clear()

        try:
            # DXcam 0.3.0 has no public output-refresh method.
            # Re-run its factory initializer to enumerate adapters
            # and outputs again.
            dxcam.__factory.__init__()

            output_details = dxcam.output_info()

        except Exception as e:
            print(
                f"DXcam inventory refresh failed: {e}",
                flush=True
            )
            return False

    print("DXcam outputs after re-enumeration:", flush=True)
    print(output_details, flush=True)

    return True
   

# --------------------------------------------------------------------------
# Temporary directory management
# --------------------------------------------------------------------------
_tempdirs = []
_partial_files = []
def _cleanup_temps():
    """Remove temporary files only when no session may be using them."""

    active_session = (
        session_thread is not None
        and session_thread.is_alive()
    )

    if _session_cleanup_incomplete or active_session:

        if _session_cleanup_incomplete:
            reason = "cleanup was incomplete"
        else:
            reason = "a recording session is still active"

        for d in list(_tempdirs):
            print(
                RED
                + "Leaving temporary files untouched because "
                + reason
                + ": "
                + d
                + RESET,
                flush=True
            )

        return

    # Clean up recording working directories.
    for d in list(_tempdirs):
        try:
            shutil.rmtree(d)

        except FileNotFoundError:
            pass

        except Exception as e:
            print(
                RED
                + f"Could not remove temporary directory at exit: {e}"
                + RESET,
                flush=True
            )

    # Retry cleanup of incomplete output files.
    for path in list(_partial_files):
        try:
            os.remove(path)

        except FileNotFoundError:
            pass

        except Exception as e:
            print(
                RED
                + f"Could not remove incomplete staging file at exit: "
                  f"{path}: {e}"
                + RESET,
                flush=True
            )

        if not os.path.exists(path):
            _partial_files.remove(path)
atexit.register(_cleanup_temps)

def _remove_tempdir(tmpdir):
    """Delete temporary files only when no worker may still be using them."""

    if not tmpdir:
        return True

    if not os.path.exists(tmpdir):
        if tmpdir in _tempdirs:
            _tempdirs.remove(tmpdir)
        return True

    # Preserve files if a worker or resource could still be using them.
    if _session_cleanup_incomplete:
        if tmpdir in _tempdirs:
            _tempdirs.remove(tmpdir)

        print(
            RED
            + "Temporary files preserved because cleanup is incomplete: "
            + tmpdir
            + RESET,
            flush=True
        )
        return False

    try:
        shutil.rmtree(tmpdir)

    except Exception as e:
        print(
            RED
            + f"Temporary directory cleanup failed: {e}"
            + RESET,
            flush=True
        )
        return False

    if os.path.exists(tmpdir):
        print(
            RED
            + f"Temporary directory still exists after cleanup: {tmpdir}"
            + RESET,
            flush=True
        )
        return False

    if tmpdir in _tempdirs:
        _tempdirs.remove(tmpdir)

    return True

def _active_time_from_perf(perf_time, epoch, pauses):
    """Convert host-clock time into active recording time."""
    paused_duration = 0.0

    for pause_start, pause_end in pauses:
        overlap_start = max(epoch, pause_start)
        overlap_end = min(perf_time, pause_end)

        if overlap_end > overlap_start:
            paused_duration += overlap_end - overlap_start

    return max(0.0, perf_time - epoch - paused_duration)


def _snapshot_pause_intervals():
    """Get completed pauses, including a currently active pause."""
    with pause_lock:
        pauses = list(pause_intervals)

        if pause_mark is not None:
            pause_end = time.perf_counter()
            if pause_end > pause_mark:
                pauses.append((pause_mark, pause_end))

    return sorted(pauses)

def _log_chunk_timing(label, chunks):
    """Report timestamp gaps, excluding intentional recording pauses."""

    if chunks is None:
        print(f"{label}: no chunks available.")
        return

    is_spool = isinstance(chunks, AudioChunkSpool)

    if is_spool:
        ordered = sorted(chunks.chunks, key=lambda item: item[0])
    else:
        ordered = sorted(chunks, key=lambda item: item[0])

    if len(ordered) < 2:
        print(f"{label}: not enough chunks for timing analysis.")
        return

    pauses = _snapshot_pause_intervals()

    gaps_ms = []
    pause_transitions = 0

    for previous, current in zip(ordered, ordered[1:]):

        if is_spool:
            previous_start = previous[0]
            previous_length = previous[2]
            current_start = current[0]
        else:
            previous_start, previous_data = previous
            current_start = current[0]
            previous_length = len(previous_data)

        crossed_pause = any(
            pause_start < current_start
            and pause_end > previous_start
            for pause_start, pause_end in pauses
        )

        if crossed_pause:
            pause_transitions += 1
            continue

        expected_next = (
            previous_start + previous_length / SAMPLE_RATE
        )

        gap_ms = (current_start - expected_next) * 1000
        gaps_ms.append(gap_ms)

    if not gaps_ms:
        print(f"{label}: no continuous chunk transitions to analyze.")
        return

    gaps_ms = np.asarray(gaps_ms)
    absolute_gaps = np.abs(gaps_ms)

    print(
        f"{label} chunk timing: "
        f"chunks={len(ordered)}, "
        f"median={np.median(gaps_ms):+.3f} ms, "
        f"mean={np.mean(gaps_ms):+.3f} ms, "
        f"total_gap={np.sum(gaps_ms):+.3f} ms, "
        f"p95_abs={np.percentile(absolute_gaps, 95):.3f} ms, "
        f"min={np.min(gaps_ms):+.3f} ms, "
        f"max={np.max(gaps_ms):+.3f} ms, "
        f">5ms={np.count_nonzero(absolute_gaps > 5)}, "
        f">20ms={np.count_nonzero(absolute_gaps > 20)}, "
        f">50ms={np.count_nonzero(absolute_gaps > 50)}, "
        f"pause_transitions={pause_transitions}"
    )

def _assemble_timed_audio(chunks, epoch, pauses, storage_dir):
    """
    Reconstruct audio while preserving sample continuity.

    Supports both:
      - Existing lists of (timestamp, numpy array)
      - AudioChunkSpool objects containing timestamped disk offsets

    The final aligned audio is disk-backed to avoid allocating the
    complete recording in RAM.
    """

    empty = np.zeros((0, CHANNELS), dtype=np.int16)

    if epoch is None:
        return empty

    is_spool = isinstance(chunks, AudioChunkSpool)

    if is_spool:
        source_chunks = chunks.chunks
    else:
        source_chunks = chunks

    if not source_chunks:
        return empty

    source_audio = None
    normalized = []

    try:
        if is_spool:
            # Spool metadata:
            # (timestamp, file_offset_frames, frame_count)

            for timestamp, offset_frames, frame_count in source_chunks:
                if frame_count > 0:
                    normalized.append((
                        float(timestamp),
                        int(offset_frames),
                        None,
                        int(frame_count)
                    ))

            if not normalized:
                return empty

            frame_bytes = CHANNELS * 2
            file_size = os.path.getsize(chunks.path)

            if file_size % frame_bytes != 0:
                raise RuntimeError(
                    f"{chunks.label} audio spool has an incomplete frame."
                )

            source_frame_count = file_size // frame_bytes

            # Validate every recorded disk range before mapping the file.
            for _, offset_frames, _, frame_count in normalized:
                if (
                    offset_frames < 0
                    or offset_frames + frame_count > source_frame_count
                ):
                    raise RuntimeError(
                        f"{chunks.label} audio spool contains an invalid "
                        "chunk offset."
                    )

            source_audio = np.memmap(
                chunks.path,
                dtype="<i2",
                mode="r",
                shape=(source_frame_count, CHANNELS)
            )

        else:
            # Preserve the original list-based behavior.
            for chunk_start, chunk in source_chunks:
                data = np.asarray(chunk)

                if data.ndim == 1:
                    data = data.reshape(-1, 1)

                if data.shape[1] == 1:
                    data = np.repeat(data, CHANNELS, axis=1)
                elif data.shape[1] > CHANNELS:
                    data = data[:, :CHANNELS]

                data = data.astype(np.int16, copy=False)

                if len(data):
                    normalized.append((
                        float(chunk_start),
                        None,
                        data,
                        len(data)
                    ))

        normalized.sort(key=lambda item: item[0])

        if not normalized:
            return empty

        # Build groups using chunk references and metadata.
        groups = []

        group_start = normalized[0][0]
        group_chunks = [normalized[0]]

        previous_start = normalized[0][0]
        previous_length = normalized[0][3]

        gap_limit = 0.050  # 50 ms

        for record in normalized[1:]:

            chunk_start = record[0]
            chunk_length = record[3]

            expected_next = (
                previous_start + previous_length / SAMPLE_RATE
            )

            gap = chunk_start - expected_next

            crossed_pause = any(
                pause_start < chunk_start
                and pause_end > previous_start
                for pause_start, pause_end in pauses
            )

            if abs(gap) > gap_limit or crossed_pause:
                groups.append((
                    group_start,
                    group_chunks
                ))

                group_start = chunk_start
                group_chunks = [record]

            else:
                group_chunks.append(record)

            previous_start = chunk_start
            previous_length = chunk_length

        groups.append((
            group_start,
            group_chunks
        ))

        # Each piece refers to a chunk and its source offset.
        pieces = []
        total_samples = 0
        segment_order = 0

        for group_start, group_chunks in groups:

            frame_count = sum(
                record[3] for record in group_chunks
            )

            first_index = max(
                0,
                int(np.ceil(
                    (epoch - group_start) * SAMPLE_RATE
                ))
            )

            if first_index >= frame_count:
                continue

            cursor = first_index
            ranges = []

            # Exclude samples captured during pauses.
            for pause_start, pause_end in pauses:

                pause_first = max(
                    first_index,
                    int(np.ceil(
                        (pause_start - group_start) * SAMPLE_RATE
                    ))
                )

                pause_last = min(
                    frame_count,
                    int(np.ceil(
                        (pause_end - group_start) * SAMPLE_RATE
                    ))
                )

                if pause_last <= cursor:
                    continue

                if pause_first > cursor:
                    ranges.append((
                        cursor,
                        min(pause_first, frame_count)
                    ))

                cursor = max(cursor, pause_last)

                if cursor >= frame_count:
                    break

            if cursor < frame_count:
                ranges.append((cursor, frame_count))

            # Convert each continuous range into references to its chunks.
            for segment_start, segment_end in ranges:

                if segment_end <= segment_start:
                    continue

                segment_perf = (
                    group_start + segment_start / SAMPLE_RATE
                )

                active_start = _active_time_from_perf(
                    segment_perf,
                    epoch,
                    pauses
                )

                segment_output_start = int(round(
                    active_start * SAMPLE_RATE
                ))

                current_segment_order = segment_order
                segment_order += 1

                group_offset = 0

                for record in group_chunks:

                    chunk_length = record[3]
                    chunk_end = group_offset + chunk_length

                    overlap_start = max(
                        segment_start,
                        group_offset
                    )

                    overlap_end = min(
                        segment_end,
                        chunk_end
                    )

                    if overlap_end > overlap_start:

                        local_start = overlap_start - group_offset
                        local_end = overlap_end - group_offset

                        piece_output_start = (
                            segment_output_start
                            + overlap_start
                            - segment_start
                        )

                        pieces.append((
                            segment_output_start,
                            current_segment_order,
                            piece_output_start,
                            record,
                            local_start,
                            local_end
                        ))

                        total_samples = max(
                            total_samples,
                            piece_output_start
                            + local_end
                            - local_start
                        )

                    group_offset = chunk_end

        if not pieces:
            return empty

        # Create a disk-backed aligned output file.
        fd, backing_path = tempfile.mkstemp(
            prefix="aligned_audio_",
            suffix=".raw",
            dir=storage_dir
        )
        os.close(fd)

        result = None

        try:
            result = np.memmap(
                backing_path,
                dtype=np.int16,
                mode="w+",
                shape=(total_samples, CHANNELS)
            )

            result[:] = 0

            def read_chunk_slice(record, local_start, local_end):
                if is_spool:
                    file_offset = record[1]

                    return source_audio[
                        file_offset + local_start:
                        file_offset + local_end
                    ]

                data = record[2]
                return data[local_start:local_end]

            # Preserve the original overlap priority.
            written_until = 0

            for (
                segment_output_start,
                current_segment_order,
                piece_output_start,
                record,
                local_start,
                local_end
            ) in sorted(
                pieces,
                key=lambda item: (
                    item[0],
                    item[1],
                    item[2]
                )
            ):

                piece_length = local_end - local_start

                write_start = max(
                    piece_output_start,
                    written_until
                )

                source_offset = write_start - piece_output_start

                if source_offset >= piece_length:
                    continue

                write_end = piece_output_start + piece_length

                result[write_start:write_end] = read_chunk_slice(
                    record,
                    local_start + source_offset,
                    local_end
                )

                written_until = write_end

            result.flush()
            return result

        except Exception:
            if result is not None:
                try:
                    result.flush()
                    result._mmap.close()
                except Exception:
                    pass

            try:
                if os.path.isfile(backing_path):
                    os.remove(backing_path)
            except OSError:
                pass

            raise

    finally:
        if source_audio is not None:
            try:
                source_audio._mmap.close()
            except Exception:
                pass

def _release_aligned_audio(audio):
    """Flush and close a disk-backed aligned audio array."""

    if not isinstance(audio, np.memmap):
        return

    backing_path = audio.filename
    mmap_handle = getattr(audio, "_mmap", None)

    try:
        audio.flush()
    except Exception as e:
        print(f"Audio mapping flush warning: {e}", flush=True)

    try:
        if mmap_handle is not None:
            mmap_handle.close()
    except Exception as e:
        print(f"Audio mapping close warning: {e}", flush=True)

    if backing_path and os.path.isfile(backing_path):
        try:
            os.remove(backing_path)
        except OSError as e:
            print(f"Audio temporary-file cleanup warning: {e}", flush=True)

def _pad_audio_to_samples(audio, target_samples, storage_dir):
    """Return audio padded with digital silence to target_samples (disk-backed)."""

    target_samples = max(0, int(target_samples))

    if target_samples <= len(audio):
        return audio

    fd, backing_path = tempfile.mkstemp(
        prefix="padded_audio_",
        suffix=".raw",
        dir=storage_dir
    )
    os.close(fd)

    result = None

    try:
        result = np.memmap(
            backing_path,
            dtype=np.int16,
            mode="w+",
            shape=(target_samples, CHANNELS)
        )
        result[:] = 0

        if len(audio):
            result[:len(audio)] = audio

        result.flush()
        _release_aligned_audio(audio)
        return result

    except Exception:
        if result is not None:
            try:
                result._mmap.close()
            except Exception:
                pass

        try:
            if os.path.isfile(backing_path):
                os.remove(backing_path)
        except OSError:
            pass

        raise


# --------------------------------------------------------------------------
# Timestamped screen-capture thread
# --------------------------------------------------------------------------

def capture():
    """Capture video frames and timestamp them against the shared clock."""
    global dropped_frames, captured_frames, capture_duration
    global recording_epoch
    global _session_cleanup_incomplete
    global pause_mark

    last_frame_time = 0.0
    camera = None

    # Remember the selected physical monitor's geometry at recording start.
    selected_monitor_signature = (
        monitor["left"],
        monitor["top"],
        monitor["width"],
        monitor["height"]
    )

    last_monitor_check = 0.0
    last_monitor_error_log = 0.0

    try:
        device_idx, output_idx = _get_dxcam_target_for_monitor(monitor)
        camera = _get_preview_camera(device_idx, output_idx)

        if camera is None:
            raise RuntimeError("Could not initialize DXcam.")

        camera.start(
            target_fps=int(round(fps)),
            video_mode=True
        )
        capture_paused.clear()
        capture_initialized.set()

        first_frame_deadline = time.monotonic() + 20.0
        first_frame_pause_started = None

        frame_interval = 1.0 / fps
        next_frame_time = time.perf_counter()

        while not stop_event.is_set():

            # Check whether the monitor being recorded still exists.
            # This also runs while the user has paused recording.
            now = time.monotonic()

            if now - last_monitor_check >= 0.5:
                last_monitor_check = now

                try:
                    available_monitors = _list_monitors()

                except Exception as e:
                    # A temporary Windows enumeration failure does not
                    # prove that the monitor has been disconnected.
                    if now - last_monitor_error_log >= 5.0:
                        print(
                            f"Recording: monitor check failed: {e}",
                            flush=True
                        )
                        last_monitor_error_log = now

                else:
                    selected_monitor_connected = any(
                        (
                            info["left"],
                            info["top"],
                            info["width"],
                            info["height"]
                        ) == selected_monitor_signature
                        for _, info in available_monitors
                    )

                    if not selected_monitor_connected:
                        monitor_lost_event.set()

                        print(
                            f"Recording monitor {selected_monitor_idx} "
                            "disconnected. Stopping recording.",
                            flush=True
                        )

                        # Pause audio and the recording timeline immediately.
                        # Do this here, not after the warning dialog is dismissed.
                        with pause_lock:
                            if not pause_event.is_set():
                                pause_mark = time.perf_counter()
                                pause_event.set()

                        capture_paused.set()
                        ui_post(_handle_monitor_disconnect)
                        break

            if pause_event.is_set():
                if (
                    not capture_ready.is_set()
                    and first_frame_pause_started is None
                ):
                    first_frame_pause_started = time.monotonic()

                capture_paused.set()
                next_frame_time = time.perf_counter()
                time.sleep(0.02)
                continue

            if first_frame_pause_started is not None:
                first_frame_deadline += (
                    time.monotonic() - first_frame_pause_started
                )
                first_frame_pause_started = None

            capture_paused.clear()

            frame = camera.grab()

            if frame is None:
                if (
                    not capture_ready.is_set()
                    and time.monotonic() >= first_frame_deadline
                ):
                    raise RuntimeError(
                        "DXcam did not provide the first frame "
                        "within 20 seconds."
                    )

                time.sleep(0.005)
                continue

            frame_perf = time.perf_counter()

            if pause_event.is_set():
                capture_paused.set()
                continue

            if (frame.shape[1], frame.shape[0]) != (
                output_width, output_height
            ):
                frame = cv2.resize(
                    frame,
                    (output_width, output_height),
                    interpolation=cv2.INTER_LINEAR
                )

            if pause_event.is_set():
                capture_paused.set()
                continue

            # The first captured frame establishes timeline zero.
            if recording_epoch is None:
                recording_epoch = frame_perf
                frame_time = 0.0
                
            else:
                with pause_lock:
                    pauses = tuple(pause_intervals)

                frame_time = _active_time_from_perf(
                    frame_perf,
                    recording_epoch,
                    pauses
                )

            last_frame_time = frame_time

            try:
                Frames.put_nowait((frame, frame_time))
            except queue.Full:
                dropped_frames += 1
            else:
                captured_frames += 1
                capture_ready.set()

            # Keep the consumer near the configured capture FPS.
            next_frame_time += frame_interval

            delay = next_frame_time - time.perf_counter()

            if delay > 0:
                time.sleep(delay)
            else:
                # Avoid back-to-back frames when processing falls behind.
                next_frame_time = (
                    time.perf_counter() + frame_interval
                )

    except Exception as e:
        print(RED + f"Capture failed: {e}" + RESET)
        capture_failed.set()
        stop_event.set()

    finally:
        capture_paused.set()

        if camera is not None:
            try:
                camera.stop()

            except Exception as e:
                print(f"DXcam stop warning: {e}", flush=True)

                # The internal DXcam thread may still be running.
                # Do not allow this camera instance to be reused.
                _session_cleanup_incomplete = True

                print(
                    RED +
                    "DXcam cleanup incomplete. Restart required "
                    "before another recording." +
                    RESET,
                    flush=True
                )

        if recording_epoch is not None:
            capture_duration = _active_time_from_perf(
                time.perf_counter(),
                recording_epoch,
                _snapshot_pause_intervals()
            )
        else:
            capture_duration = 0.0
        capture_finished.set()

# --------------------------------------------------------------------------
# Constant-frame-rate encoder thread
# --------------------------------------------------------------------------
def encode(proc):
    """Write a 30 FPS timeline, repeating the previous frame when necessary.

    Rawvideo input has no per-frame timestamp channel. Repeating frames at the
    correct output slots preserves real elapsed time without requiring PyAV.
    """
    global encoded_frames
    current_frame = None
    next_output_time = 0.0
    output_interval = 1.0 / fps_output

    def write_frame(frame):
        global encoded_frames
        proc.stdin.write(frame.tobytes())
        encoded_frames += 1

    try:
        while not capture_finished.is_set() or not Frames.empty():
            try:
                frame, frame_time = Frames.get(timeout=0.1)
            except queue.Empty:
                continue

            if current_frame is None:
                current_frame = frame
                write_frame(current_frame)  # first output frame at t=0
                next_output_time = output_interval
                continue

            # Fill every output timestamp before this newly captured frame
            # with the previous image. The new image becomes current afterward.
            while next_output_time < frame_time:
                write_frame(current_frame)
                next_output_time += output_interval
            current_frame = frame

        # Extend the final image to the end of the active recording interval.
        if current_frame is not None:
            while next_output_time < capture_duration:
                write_frame(current_frame)
                next_output_time += output_interval

    except Exception as e:
        print(
            RED + f"FFmpeg pipe broke; stopping: {e}" + RESET,
            flush=True
        )
        encoder_failed.set()
        stop_event.set()

    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass

# --------------------------------------------------------------------------
# Microphone and system-audio workers
# --------------------------------------------------------------------------
def _audio_callback(indata, frame_count, time_info, status, target):
    """Store microphone chunks with their actual capture timestamps."""
    global mic_clock_offset

    if status:
        print(status)

        if getattr(status, "input_overflow", False):
            mic_audio_interrupted.set()
            print(
                "Microphone input overflow: a short silent gap may appear.",
                flush=True
            )

    if stop_event.is_set() or not capture_ready.is_set():
        return

    if mic_clock_offset is None:
        return

    callback_perf = time.perf_counter()

    try:
        adc_time = float(time_info.inputBufferAdcTime)

        if np.isfinite(adc_time) and adc_time > 0:
            chunk_start_perf = adc_time + mic_clock_offset
        else:
            current_time = float(time_info.currentTime)

            if np.isfinite(current_time) and current_time > 0:
                chunk_start_perf = (
                    current_time
                    + mic_clock_offset
                    - frame_count / SAMPLE_RATE
                )
            else:
                chunk_start_perf = (
                    callback_perf - frame_count / SAMPLE_RATE
                )

    except (AttributeError, TypeError, ValueError):
        chunk_start_perf = (
            callback_perf - frame_count / SAMPLE_RATE
        )

    if not np.isfinite(chunk_start_perf):
        audio_failed.set()
        return

    # Avoid storing chunks captured entirely during a pause.
    if pause_event.is_set():
        with pause_lock:
            current_pause_start = pause_mark

        if (
            current_pause_start is None
            or chunk_start_perf >= current_pause_start
        ):
            return

    audio_chunk = indata.copy()

    if audio_chunk.shape[1] == 1:
        audio_chunk = np.repeat(
            audio_chunk, CHANNELS, axis=1
        )

    with audio_lock:
        target.append((chunk_start_perf, audio_chunk))

def _scan_microphones():
    """Find real microphone inputs, preferring Windows WASAPI."""

    try:
        devices = list(sounddevice.query_devices())
        hostapis = list(sounddevice.query_hostapis())
    except Exception as e:
        print(f"Microphone enumeration failed: {e}", flush=True)
        return [], None

    # Find the current global default input, if available.
    try:
        global_default = sounddevice.default.device[0]
    except Exception:
        global_default = None

    # Prefer WASAPI to avoid duplicate MME and DirectSound entries.
    api_order = []

    for i, api in enumerate(hostapis):
        if "WASAPI" in api["name"].upper():
            api_order.append(i)

    # Fall back to the host API used by the global default input.
    if (
        global_default is not None
        and 0 <= global_default < len(devices)
    ):
        default_api = devices[global_default]["hostapi"]

        if default_api not in api_order:
            api_order.append(default_api)

    # Try other host APIs only if the preferred ones have no inputs.
    for i in range(len(hostapis)):
        if i not in api_order:
            api_order.append(i)

    selected_api = None
    raw_microphones = []

    for api_index in api_order:

        candidates = []

        for i, device in enumerate(devices):

            if device["hostapi"] != api_index:
                continue

            if device["max_input_channels"] <= 0:
                continue

            name = str(device["name"]).strip()
            lower_name = name.lower()

            # Exclude generic Windows aliases and system loopback sources.
            if any(term in lower_name for term in (
                "microsoft sound mapper",
                "primary sound capture driver",
                "stereo mix",
                "loopback",
            )):
                continue

            if lower_name.startswith("pc speaker"):
                continue

            candidates.append((i, name))

        if candidates:
            selected_api = api_index
            raw_microphones = candidates
            break

    if selected_api is None:
        return [], None

    api_name = str(hostapis[selected_api]["name"])

    # Determine the default input for the chosen host API.
    default_idx = hostapis[selected_api]["default_input_device"]

    valid_indices = [i for i, _ in raw_microphones]

    if default_idx not in valid_indices:
        if global_default in valid_indices:
            default_idx = global_default
        else:
            default_idx = valid_indices[0]

    microphone_list = []
    name_counts = {}

    for device_idx, name in raw_microphones:

        key = (api_name, name)

        name_counts[name] = name_counts.get(name, 0) + 1

        label = name

        if name_counts[name] > 1:
            label += f" [{name_counts[name]}]"

        if device_idx == default_idx:
            label += " (default)"

        microphone_list.append((
            device_idx,
            label[:55],
            key
        ))

    return microphone_list, default_idx


def _find_microphone_by_key(devices, selected_key):
    """Find the same microphone without guessing between ambiguous devices.

    PortAudio indices can change after hot-plug. Prefer the stable host-API/name
    key. If the host API name changed, allow a name-only match only when there
    is exactly one candidate. Duplicate names are treated as unavailable
    rather than silently selecting a different physical microphone.
    """

    if selected_key is None:
        return None

    exact_matches = [
        item for item in devices
        if item[2] == selected_key and item[0] is not None
    ]

    if len(exact_matches) == 1:
        return exact_matches[0]

    if exact_matches:
        # Multiple identical identities cannot be distinguished safely.
        return None

    try:
        selected_name = str(selected_key[1]).strip().casefold()
    except (IndexError, TypeError):
        return None

    name_matches = [
        item for item in devices
        if item[0] is not None
        and str(item[2][1]).strip().casefold() == selected_name
    ]

    return name_matches[0] if len(name_matches) == 1 else None


def enumerate_audio_devices():
    """Initialize the microphone list and default selection."""

    global microphone_devices, selected_mic_idx, selected_mic_key, default_mic_idx

    microphone_devices, default_mic_idx = _scan_microphones()

    selected_mic_idx = default_mic_idx
    selected_mic_key = next(
        (
            key
            for device_idx, _label, key in microphone_devices
            if device_idx == selected_mic_idx
        ),
        None
    )

    # Remember each available microphone's native rate for sessions that
    # begin while that selected endpoint is temporarily disconnected.
    for device_idx, _label, key in microphone_devices:
        try:
            info = sounddevice.query_devices(device_idx)
            rate = int(round(float(info["default_samplerate"])))
            if rate > 0:
                _microphone_sample_rates.setdefault(key, rate)
        except Exception:
            pass

def _get_native_microphone_signature():
    """Get the current Windows microphone endpoints directly."""

    global _last_microphone_enumeration_error

    try:
        microphones = sc.all_microphones(include_loopback=False)

        microphone_ids = tuple(sorted(
            (str(mic.id), str(mic.name))
            for mic in microphones
        ))

        try:
            default_id = str(sc.default_microphone().id)
        except Exception:
            default_id = None

        # Include the default device so default changes are detected too.
        return default_id, microphone_ids

    except Exception as e:
        now = time.monotonic()
        if now - _last_microphone_enumeration_error >= 5.0:
            print(
                f"Windows microphone enumeration failed: {e}",
                flush=True
            )
            _last_microphone_enumeration_error = now
        return None


def _refresh_portaudio_device_list(allow_active_recording=False):
    """Reinitialize PortAudio after all of this process's input streams close.

    The normal GUI poll may refresh only while idle. The microphone recovery
    loop may opt in during recording, but only after its invalidated InputStream
    has been closed. System-audio capture uses SoundCard/WASAPI, not PortAudio.
    """

    if not allow_active_recording and (
        recording
        or recording_finishing
        or (
            session_thread is not None
            and session_thread.is_alive()
        )
    ):
        return False

    initialized_count = getattr(sounddevice, "_initialized", None)

    if initialized_count is None:
        print(
            "Cannot refresh PortAudio: initialization state unavailable.",
            flush=True
        )
        return False

    target_count = max(1, int(initialized_count))

    try:
        # Terminate every existing initialization reference.
        for _ in range(int(initialized_count)):
            sounddevice._terminate()

        # Initialize again so PortAudio enumerates the current devices.
        for _ in range(target_count):
            sounddevice._initialize()

        print("PortAudio device inventory refreshed.", flush=True)
        return True

    except Exception as e:
        print(
            f"PortAudio device refresh failed: {e}",
            flush=True
        )

        # Try to restore the original initialized state.
        try:
            current_count = int(
                getattr(sounddevice, "_initialized", 0)
            )

            while current_count < target_count:
                sounddevice._initialize()
                current_count = int(sounddevice._initialized)

        except Exception as recovery_error:
            print(
                f"PortAudio recovery failed: {recovery_error}",
                flush=True
            )

        return False

def _is_wasapi_device_invalidated(error):
    """Return True when Windows reports that the audio endpoint disappeared."""

    message = str(error).lower()

    return (
        "0x88890004" in message
        or (
            isinstance(error, IndexError)
            and "no device with id" in message
        )
    )


def _find_replacement_default_speaker(previous_speaker_id):
    """
    Look for a newly selected Windows default speaker.

    Do not reuse the old speaker object. A same-ID endpoint is
    accepted only after fresh enumeration remains stable.
    """

    deadline = (
        time.monotonic() + SYSTEM_AUDIO_RECONNECT_TIMEOUT
    )

    enumeration_error_reported = False
    same_id_candidate_since = None

    while not stop_event.is_set():

        try:
            # Obtain fresh device objects after the disconnection.
            available_speakers = sc.all_speakers()
            default_speaker = sc.default_speaker()

            default_id = getattr(default_speaker, "id", None)

            speakers_by_id = {
                speaker.id: speaker
                for speaker in available_speakers
            }

            # Accept a different default immediately.
            # Allow the same endpoint ID after it remains visible
            # in a fresh enumeration for 0.75 seconds.
            if default_id is not None and default_id in speakers_by_id:
                candidate = speakers_by_id[default_id]

                if default_id != previous_speaker_id:
                    return candidate

                if same_id_candidate_since is None:
                    same_id_candidate_since = time.monotonic()

                elif time.monotonic() - same_id_candidate_since >= 0.75:
                    return candidate

            else:
                same_id_candidate_since = None

        except Exception as e:
            # Device enumeration can temporarily fail during unplugging.
            same_id_candidate_since = None
            if not enumeration_error_reported:
                print(
                    f"WASAPI device re-enumeration failed: {e}",
                    flush=True
                )
                enumeration_error_reported = True

        remaining = deadline - time.monotonic()

        if remaining <= 0:
            break

        stop_event.wait(
            min(SYSTEM_AUDIO_RECONNECT_INTERVAL, remaining)
        )

    return None


def _release_wasapi_recorder_handles(recorder):
    """
    Best-effort COM cleanup when SoundCard's recorder.__exit__()
    fails before releasing its internal COM interfaces.
    """

    global _session_cleanup_incomplete

    try:
        from soundcard import mediafoundation as sc_mediafoundation

    except Exception as e:
        _session_cleanup_incomplete = True

        print(
            RED
            + f"Could not access SoundCard COM cleanup: {e}"
            + RESET,
            flush=True
        )

        return False

    cleanup_ok = True

    # SoundCard's Windows recorder owns these two COM interface pointers.
    for attribute in ("_ppCaptureClient", "_ptr"):

        pointer = getattr(recorder, attribute, None)

        if pointer is None:
            continue

        try:
            sc_mediafoundation._com.release(pointer)
            setattr(recorder, attribute, None)

        except Exception as e:
            cleanup_ok = False

            print(
                RED
                + f"WASAPI COM release failed ({attribute}): {e}"
                + RESET,
                flush=True
            )

    if not cleanup_ok:
        _session_cleanup_incomplete = True

        print(
            RED
            + "WASAPI COM cleanup incomplete. Restart required "
              "before another recording."
            + RESET,
            flush=True
        )

    return cleanup_ok


def _capture_system_audio_from_speaker(speaker, spool):
    """Capture system audio from one freshly selected speaker."""

    # Use the unique backend ID rather than fuzzy matching by speaker name.
    loopback_mic = sc.get_microphone(
        id=speaker.id,
        include_loopback=True
    )

    if loopback_mic is None:
        raise RuntimeError(
            f"Could not find loopback for {speaker.name}."
        )

    recorder = loopback_mic.recorder(
    samplerate=SAMPLE_RATE,
    channels=CHANNELS,
    blocksize=4096
    )

    entered = False
    primary_error = None
    primary_traceback = None

    try:
        # Manage the context manually so a failing __exit__ cannot
        # replace the original error from record().
        recorder.__enter__()
        entered = True

        system_ready.set()

        # Discard audio captured before video starts.
        while not capture_ready.is_set() and not stop_event.is_set():
            recorder.record(numframes=1024)

        # Track the audio timeline by counting returned samples.
        next_chunk_start_perf = None

        while not stop_event.is_set():

            with warnings.catch_warnings(record=True) as caught:
                data = recorder.record(numframes=1024)

            read_end = time.perf_counter()

            discontinuity = False

            for item in caught:
                warning_text = str(item.message)

                if "data discontinuity in recording" in warning_text.lower():
                    discontinuity = True
                else:
                    print(
                        f"WASAPI warning: {warning_text}",
                        flush=True
                    )

            if discontinuity:
                system_audio_discontinuity.set()

                print(
                    "WASAPI reported a system-audio data discontinuity.",
                    flush=True
                )

            if data is None or len(data) == 0:
                continue

            if next_chunk_start_perf is None:
                chunk_start_perf = (
                    read_end - len(data) / SAMPLE_RATE
                )
            else:
                chunk_start_perf = next_chunk_start_perf

            # Advance even if this chunk is discarded during a pause.
            next_chunk_start_perf = (
                chunk_start_perf + len(data) / SAMPLE_RATE
            )

            if pause_event.is_set():
                with pause_lock:
                    current_pause_start = pause_mark

                if (
                    current_pause_start is None
                    or chunk_start_perf >= current_pause_start
                ):
                    continue

            chunk_int16 = (
                np.clip(data, -1.0, 1.0) * 32767.0
            ).astype("<i2")

            if not spool.append((
                chunk_start_perf,
                chunk_int16
            )):
                if not stop_event.is_set():
                    audio_failed.set()

    except Exception as e:
        # Preserve the original error and its traceback.
        primary_error = e
        primary_traceback = e.__traceback__

    finally:
        if entered:
            try:
                recorder.__exit__(None, None, None)

            except Exception as cleanup_error:
                print(
                    RED
                    + f"WASAPI recorder close warning: {cleanup_error}"
                    + RESET,
                    flush=True
                )

                # Do not overwrite an earlier record() exception.
                if primary_error is None:
                    primary_error = cleanup_error
                    primary_traceback = cleanup_error.__traceback__

                # SoundCard's Windows __exit__ can raise before releasing
                # its COM pointers. Release those pointers as a fallback.
                _release_wasapi_recorder_handles(recorder)

        else:
            # __enter__ can also fail after partially creating COM objects.
            _release_wasapi_recorder_handles(recorder)

    if primary_error is not None:
        raise primary_error.with_traceback(primary_traceback)


def _record_system_audio_thread(spool):
    """Record system audio and recover when its Windows endpoint disappears."""

    com_initialized = False

    try:
        result = ctypes.windll.ole32.CoInitialize(None)
        com_initialized = result in (0, 1)

        speaker = sc.default_speaker()

        if speaker is None or getattr(speaker, "id", None) is None:
            raise RuntimeError(
                "Windows has no usable default playback device."
            )

        while not stop_event.is_set():

            print(
                f"System audio output device: {speaker.name}",
                flush=True
            )

            try:
                _capture_system_audio_from_speaker(speaker, spool)

                # Normal exit means recording was stopped.
                return

            except Exception as e:

                if not _is_wasapi_device_invalidated(e):
                    # Unexpected errors retain the existing failure behavior.
                    raise

                system_audio_interrupted.set()

                print(
                    RED
                    + "WASAPI playback endpoint was invalidated. "
                      "Checking for a new default output device..."
                    + RESET,
                    flush=True
                )

                replacement = _find_replacement_default_speaker(
                    speaker.id
                )

                if replacement is None:
                    print(
                        RED
                        + "No replacement default playback device became "
                          "available. System-audio capture is stopping; "
                          "microphone and video recording will continue."
                        + RESET,
                        flush=True
                    )

                    return

                speaker = replacement

                print(
                    "Reconnected system audio to: "
                    f"{speaker.name}",
                    flush=True
                )

    except Exception as e:
        print(
            RED + f"WASAPI Loopback failed unexpectedly: {e}" + RESET,
            flush=True
        )

        traceback.print_exc()
        audio_failed.set()

    finally:
        # Always unblock record_audio(), even if WASAPI initialization failed.
        system_ready.set()

        if com_initialized:
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception as e:
                print(
                    RED + f"WASAPI COM shutdown warning: {e}" + RESET,
                    flush=True
                )

def _write_mixed_audio_wav(path, mic, loop, use_aec=False):
    """Optionally AEC-process the microphone, then mix both audio sources."""
    temporary_path = path + ".partial"
    total_samples = max(len(mic), len(loop))
    chunk_frames = SAMPLE_RATE * 10

    # Keep the old behavior by default, but allow AEC to be disabled per session.
    aec = None

    if use_aec:
        try:
            aec = AudioProcessor(
                sample_rate=SAMPLE_RATE,
                num_channels=CHANNELS,
                echo_cancellation=True,
                noise_suppression=False,
                auto_gain_control=False,
                stream_delay_ms=0,
            )
        except Exception as e:
            print(
                RED + f"WebRTC AEC initialization failed: {e}. "
                "Using raw microphone." + RESET,
                flush=True
            )
    else:
        print("AEC disabled; using the original microphone signal.", flush=True)

    def write_chunks(processor):
        aec_error = None

        with wave.open(temporary_path, "wb") as wav_file:
            wav_file.setnchannels(CHANNELS)
            wav_file.setsampwidth(2)
            wav_file.setframerate(SAMPLE_RATE)

            for start in range(0, total_samples, chunk_frames):
                end = min(start + chunk_frames, total_samples)
                frame_count = end - start

                # Allocate only the current chunk.
                mic_chunk = np.zeros(
                    (frame_count, CHANNELS),
                    dtype=np.int16
                )
                loop_chunk = np.zeros_like(mic_chunk)

                # Copy available microphone samples.
                mic_end = min(end, len(mic))
                if start < mic_end:
                    mic_chunk[:mic_end - start] = mic[start:mic_end]

                # Copy available system-audio samples.
                loop_end = min(end, len(loop))
                if start < loop_end:
                    loop_chunk[:loop_end - start] = loop[start:loop_end]

                if processor is not None:
                    try:
                        clean_interleaved = np.asarray(
                            processor.process(
                                mic_chunk.reshape(-1),
                                loop_chunk.reshape(-1),
                            )
                        )

                        if clean_interleaved.size != mic_chunk.size:
                            raise RuntimeError(
                                "Unexpected AEC output length: "
                                f"{clean_interleaved.size}"
                            )

                        mic_for_mix = (
                            clean_interleaved
                            .reshape(frame_count, CHANNELS)
                            .astype(np.int16, copy=False)
                        )

                    except Exception as e:
                        aec_error = e
                        break

                else:
                    mic_for_mix = mic_chunk

                # Mix cleaned microphone with ORIGINAL system audio.
                mixed_chunk = mic_for_mix.astype(np.int32)
                mixed_chunk += (loop_chunk * 0.7).astype(np.int32)

                np.clip(
                    mixed_chunk,
                    -32768,
                    32767,
                    out=mixed_chunk
                )

                # Write this chunk directly to the WAV file.
                wav_file.writeframesraw(
                    mixed_chunk.astype("<i2", copy=False).tobytes()
                )

        return aec_error

    if aec is not None:
        aec_error = write_chunks(aec)

        if aec_error is not None:
            print(
                RED + f"WebRTC AEC failed: {aec_error}. "
                "Using raw microphone." + RESET
            )

            # Rewrite the partial file using the original microphone.
            write_chunks(None)

    else:
        write_chunks(None)

    os.replace(temporary_path, path)
    return total_samples

def _write_single_source_audio_wav(path, audio):
    """Stream aligned audio to WAV without loading the entire recording into RAM."""
    temporary_path = path + ".partial"
    chunk_frames = SAMPLE_RATE * 10

    with wave.open(temporary_path, "wb") as wav_file:
        wav_file.setnchannels(CHANNELS)
        wav_file.setsampwidth(2)
        wav_file.setframerate(SAMPLE_RATE)

        for start in range(0, len(audio), chunk_frames):
            end = min(start + chunk_frames, len(audio))

            chunk = np.asarray(
                audio[start:end],
                dtype="<i2"
            )

            wav_file.writeframesraw(
                chunk.tobytes(order="C")
            )
    os.replace(temporary_path, path)
    return len(audio)

def _post_microphone_status(message=None, color="#e5b567", restore=False):
    """Update the status label safely from the audio worker thread."""

    def update_status():
        if not recording or recording_finishing:
            return

        if restore:
            if pause_event.is_set():
                set_status("Paused", AMBER)
            else:
                set_status("Recording", ACCENT)
        else:
            set_status(message, color)

    ui_post(update_status)


def _open_microphone_stream(
    device_idx,
    spool,
    finished_event,
    device_key=None,
    required_rate=None,
):
    """Open the exact requested PortAudio input and calibrate its clock.

    When required_rate is supplied (during recovery), the session sample rate
    is kept unchanged so microphone, system audio, AEC, and WAV timestamps
    remain on one sample-rate timeline.
    """

    global SAMPLE_RATE, mic_clock_offset

    device_info = sounddevice.query_devices(device_idx)
    mic_channels = min(
        CHANNELS,
        int(device_info["max_input_channels"])
    )

    if mic_channels < 1:
        raise RuntimeError("The selected microphone has no input channels.")

    device_default_rate = int(round(
        float(device_info["default_samplerate"])
    ))

    if required_rate is not None:
        candidate_rates = [int(required_rate)]
    else:
        candidate_rates = []
        for rate in (
            DEFAULT_SAMPLE_RATE,
            device_default_rate,
            48000,
            32000,
            16000,
        ):
            if rate > 0 and rate not in candidate_rates:
                candidate_rates.append(rate)

    selected_rate = None
    rejected_rates = []

    for rate in candidate_rates:
        try:
            sounddevice.check_input_settings(
                device=device_idx,
                channels=mic_channels,
                dtype=DTYPE,
                samplerate=rate,
            )
            selected_rate = rate
            break
        except Exception as e:
            reason = " ".join(str(e).split())
            rejected_rates.append(f"{rate} Hz: {reason[:160]}")
            continue

    if rejected_rates:
        print(
            "Microphone sample-rate candidates rejected: "
            + "; ".join(rejected_rates),
            flush=True
        )

    if selected_rate is None:
        raise RuntimeError(
            "The selected microphone does not support the required "
            f"sample rate: {candidate_rates}"
        )

    # Set this before start(): the callback uses SAMPLE_RATE to timestamp data.
    SAMPLE_RATE = selected_rate
    mic_clock_offset = None
    finished_event.clear()

    stream = sounddevice.InputStream(
        samplerate=SAMPLE_RATE,
        channels=mic_channels,
        dtype=DTYPE,
        device=device_idx,
        callback=lambda *a, target=spool: _audio_callback(
            *a, target=target
        ),
        finished_callback=finished_event.set,
    )

    try:
        actual_rate = float(stream.samplerate)

        if abs(actual_rate - SAMPLE_RATE) > 0.5:
            raise RuntimeError(
                f"PortAudio opened the microphone at {actual_rate:g} Hz, "
                f"but the recording session expects {SAMPLE_RATE} Hz."
            )

        stream.start()

        before = time.perf_counter()
        stream_time = stream.time
        after = time.perf_counter()

        mic_clock_offset = (
            (before + after) / 2.0
        ) - stream_time

    except Exception:
        mic_clock_offset = None
        try:
            stream.close()
        except Exception:
            pass
        raise

    if device_key is not None:
        _microphone_sample_rates[device_key] = SAMPLE_RATE

    print(
        f"Microphone input device: {device_info['name']}",
        flush=True
    )
    print(
        f"Microphone sample rate selected: {SAMPLE_RATE} Hz",
        flush=True
    )
    print(
        f"Microphone clock calibrated: {mic_clock_offset:.6f}s",
        flush=True
    )

    return stream


def _close_microphone_stream(stream):
    """Close one microphone stream without affecting other audio sources."""

    global mic_clock_offset
    mic_clock_offset = None

    if stream is None:
        return True

    try:
        if stream.active:
            stream.stop()
    except Exception as e:
        print(f"Microphone stream stop warning: {e}", flush=True)

    try:
        stream.close()
        return True
    except Exception as e:
        print(f"Microphone stream close warning: {e}", flush=True)
        return False


def record_audio(path):
    """Record audio and recover the same selected microphone after hot-plug."""

    global SAMPLE_RATE
    global selected_mic_idx, selected_mic_key, _native_microphone_signature
    global mic_clock_offset, _session_cleanup_incomplete
    global _active_mic_spool, _active_loop_spool

    # Snapshot the selected identity for this recording. Never follow a new
    # Windows default input automatically during this session.
    mic_device_key = selected_mic_key

    if mic_device_key is None and selected_mic_idx is not None:
        mic_device_key = next(
            (
                key
                for device_idx, _label, key in microphone_devices
                if device_idx == selected_mic_idx
            ),
            None
        )

    # Reuse the last known working rate if the selected endpoint is absent at
    # recording start. The rate cannot change after system-audio capture starts.
    SAMPLE_RATE = (
        _microphone_sample_rates.get(mic_device_key, DEFAULT_SAMPLE_RATE)
        if audio_mode in ("mic", "mic+system") and mic_device_key is not None
        else DEFAULT_SAMPLE_RATE
    )

    # Resolve the selected identity against the current PortAudio inventory.
    # This also handles a jack change immediately before Record is pressed,
    # when the idle GUI poll may not yet have refreshed the device indices.
    # Preserve the exact UI-selected PortAudio index while the current
    # inventory still associates it with the selected identity. This matters
    # when two devices have identical names; recovery will refuse to guess
    # between them after their indices are rebuilt.
    initial_mic_entry = next(
        (
            item for item in microphone_devices
            if item[0] == selected_mic_idx
            and item[2] == mic_device_key
            and item[0] is not None
        ),
        None
    )

    if initial_mic_entry is None:
        initial_mic_entry = _find_microphone_by_key(
            microphone_devices,
            mic_device_key
        )

    mic_initial_index = (
        initial_mic_entry[0]
        if initial_mic_entry is not None
        else None
    )

    if initial_mic_entry is not None:
        # A unique name-only match may mean Windows changed the host API label.
        mic_device_key = initial_mic_entry[2]
        selected_mic_key = mic_device_key

    if (
        mic_device_key is not None
        and audio_mode in ("mic", "mic+system")
    ):
        current_native_signature = _get_native_microphone_signature()

        if (
            mic_initial_index is None
            or microphone_inventory_dirty.is_set()
            or (
                current_native_signature is not None
                and current_native_signature != _native_microphone_signature
            )
        ):
            if _refresh_portaudio_device_list(allow_active_recording=True):
                refreshed_devices, _ = _scan_microphones()
                refreshed_entry = _find_microphone_by_key(
                    refreshed_devices,
                    mic_device_key
                )
                mic_initial_index = (
                    refreshed_entry[0]
                    if refreshed_entry is not None
                    else None
                )

                if refreshed_entry is not None:
                    mic_device_key = refreshed_entry[2]
                    selected_mic_key = mic_device_key

                selected_mic_idx = mic_initial_index

                refreshed_signature = _get_native_microphone_signature()
                if refreshed_signature is not None:
                    _native_microphone_signature = refreshed_signature

                # The UI poll will reconcile the visible dropdown after the
                # session, even if the device returns to its original state.
                microphone_inventory_dirty.set()
            else:
                # Never risk opening a stale PortAudio index that may now
                # identify a different physical microphone.
                mic_initial_index = None
                selected_mic_idx = None

    mic_clock_offset = None
    _active_mic_spool = None
    _active_loop_spool = None

    mic_spool = None
    loop_spool = None
    mic_stream = None
    mic_finished = threading.Event()
    mic_retry_index = None
    mic_next_retry_at = 0.0
    mic_inventory_retry_at = None
    system_thread = None

    print(RED + "recording..." + RESET)

    # 1. Create a microphone spool even if the selected endpoint is currently
    # absent. This lets us preserve silence and resume the same device later.
    if audio_mode in ("mic", "mic+system"):
        try:
            mic_spool = AudioChunkSpool(
                os.path.join(
                    os.path.dirname(os.path.abspath(path)),
                    "microphone.raw"
                ),
                "Microphone"
            )
            _active_mic_spool = mic_spool

            if mic_device_key is None:
                print(
                    "No microphone is selected. The microphone track will "
                    "remain silent; no other input will be selected automatically.",
                    flush=True
                )
                _post_microphone_status("No microphone selected")
            else:
                mic_retry_index = mic_initial_index

                if mic_retry_index is None:
                    print(
                        "Selected microphone is currently unavailable. "
                        "Waiting for that same device; no fallback microphone "
                        "will be selected.",
                        flush=True
                    )
                    _post_microphone_status("Microphone disconnected — waiting")
                    mic_audio_interrupted.set()
                else:
                    try:
                        mic_stream = _open_microphone_stream(
                            mic_retry_index,
                            mic_spool,
                            mic_finished,
                            device_key=mic_device_key,
                        )
                        mic_retry_index = None
                    except Exception as e:
                        print(
                            RED
                            + f"Microphone startup failed: {e}. "
                              "Will retry the selected microphone."
                            + RESET,
                            flush=True
                        )
                        _post_microphone_status("Reconnecting microphone...")
                        mic_audio_interrupted.set()
                        mic_next_retry_at = (
                            time.monotonic()
                            + MICROPHONE_RECONNECT_RETRY_SECONDS
                        )

        except Exception as e:
            print(
                RED + f"Microphone setup failed: {e}" + RESET,
                flush=True
            )
            audio_failed.set()

    # 2. Setup System Audio independently of the microphone lifecycle.
    if audio_mode in ("system", "mic+system"):
        try:
            loop_spool = AudioChunkSpool(
                os.path.join(
                    os.path.dirname(os.path.abspath(path)),
                    "system.raw"
                ),
                "System audio"
            )

            _active_loop_spool = loop_spool

            system_thread = threading.Thread(
                target=_record_system_audio_thread,
                args=(loop_spool,),
                daemon=True
            )
            system_thread.start()

        except Exception as e:
            print(RED + f"System audio startup failed: {e}" + RESET)
            audio_failed.set()
            system_thread = None

    if mic_spool is None and system_thread is None:
        print(RED + "No usable audio device for the selected source." + RESET)
        audio_failed.set()
        audio_started.set()
        return

    # Wait until WASAPI is actually initialized.
    if system_thread is not None:
        if not system_ready.wait(timeout=5.0):
            print(RED + "WASAPI initialization timed out." + RESET)
            audio_failed.set()

    # All selected sources are initialized or in a recoverable waiting state.
    audio_started.set()

    # PortAudio's device inventory is frozen until it is reinitialized.
    last_native_signature = (
        _get_native_microphone_signature()
        if mic_spool is not None and mic_device_key is not None
        else None
    )

    last_native_signature_check = time.monotonic()

    pending_signature = None
    pending_signature_since = 0.0

    def close_current_mic():
        nonlocal mic_stream
        global _session_cleanup_incomplete

        close_ok = _close_microphone_stream(mic_stream)
        mic_stream = None

        if not close_ok:
            _session_cleanup_incomplete = True
            print(
                RED
                + "Microphone stream could not be closed safely. "
                  "Restart Screen Recorder before recording again."
                + RESET,
                flush=True
            )

        return close_ok

    def refresh_and_reopen_selected_mic():
        """Re-enumerate PortAudio and open only the original device key."""
        nonlocal mic_stream, mic_retry_index, mic_next_retry_at
        nonlocal mic_inventory_retry_at, last_native_signature
        nonlocal mic_device_key
        global selected_mic_key, selected_mic_idx

        if not close_current_mic():
            return

        if mic_device_key is None or stop_event.is_set():
            return

        # This is safe only because close_current_mic() has closed the old
        # InputStream. The SoundCard system-audio thread is independent.
        if not _refresh_portaudio_device_list(allow_active_recording=True):
            mic_retry_index = None
            mic_inventory_retry_at = (
                time.monotonic()
                + MICROPHONE_RECONNECT_RETRY_SECONDS
            )
            print(
                "Microphone device-list refresh failed; will retry.",
                flush=True
            )
            _post_microphone_status("Reconnecting microphone...")
            return

        last_native_signature = _get_native_microphone_signature()
        microphone_inventory_dirty.set()
        available_devices, _new_default = _scan_microphones()
        selected_entry = _find_microphone_by_key(
            available_devices,
            mic_device_key
        )

        if selected_entry is None:
            mic_retry_index = None
            mic_inventory_retry_at = None
            print(
                "Selected microphone disconnected or unavailable. "
                "The microphone track will contain silence until the same "
                "selected device returns.",
                flush=True
            )
            _post_microphone_status("Microphone disconnected — waiting")
            return

        mic_retry_index = selected_entry[0]
        mic_inventory_retry_at = None
        mic_device_key = selected_entry[2]
        selected_mic_key = mic_device_key
        selected_mic_idx = mic_retry_index

        try:
            mic_stream = _open_microphone_stream(
                mic_retry_index,
                mic_spool,
                mic_finished,
                device_key=mic_device_key,
                required_rate=SAMPLE_RATE,
            )
            mic_inventory_retry_at = None
            print(
                f"Microphone reconnected: {selected_entry[1]}",
                flush=True
            )
            _post_microphone_status(restore=True)
            mic_retry_index = None

        except Exception as e:
            mic_stream = None
            mic_next_retry_at = (
                time.monotonic()
                + MICROPHONE_RECONNECT_RETRY_SECONDS
            )
            print(
                RED
                + f"Could not reopen the selected microphone: {e}. "
                  "Will retry without switching devices."
                + RESET,
                flush=True
            )
            _post_microphone_status("Reconnecting microphone...")

    # If the selected device disappeared between the idle poll and Record,
    # refresh once now. A failed initial stream start also gets this retry.
    if mic_spool is not None and mic_device_key is not None and mic_stream is None:
        refresh_and_reopen_selected_mic()

    try:
        while not stop_event.wait(MICROPHONE_RECONNECT_CHECK_INTERVAL):

            if mic_spool is None or mic_device_key is None:
                continue

            now = time.monotonic()

            current_signature = None
            stable_endpoint_change = False

            # Enumerate Windows devices less frequently.
            if (
                now - last_native_signature_check
                >= MICROPHONE_DEVICE_ENUMERATION_INTERVAL
            ):
                last_native_signature_check = now
                current_signature = _get_native_microphone_signature()

            # Debounce Windows endpoint notifications/poll results so a brief
            # intermediate enumeration state does not cause repeated restarts.
            if current_signature is not None:
                if current_signature != last_native_signature:
                    if current_signature != pending_signature:
                        pending_signature = current_signature
                        pending_signature_since = now
                    elif (
                        now - pending_signature_since
                        >= MICROPHONE_RECONNECT_STABLE_SECONDS
                    ):
                        stable_endpoint_change = True
                        last_native_signature = current_signature
                        pending_signature = None
                else:
                    pending_signature = None

            stream_inactive = False

            if mic_stream is not None:
                stream_inactive = mic_finished.is_set()
                if not stream_inactive:
                    try:
                        stream_inactive = not mic_stream.active
                    except Exception:
                        stream_inactive = True

            if stream_inactive or stable_endpoint_change:
                _post_microphone_status("Reconnecting microphone...")
                mic_audio_interrupted.set()

                if stream_inactive:
                    print(
                        "Microphone input stream became inactive. "
                        "Attempting to recover the same selected device...",
                        flush=True
                    )
                else:
                    print(
                        "Microphone endpoint configuration changed. "
                        "Checking the selected device...",
                        flush=True
                    )

                refresh_and_reopen_selected_mic()

            elif (
                mic_stream is None
                and mic_inventory_retry_at is not None
                and now >= mic_inventory_retry_at
            ):
                refresh_and_reopen_selected_mic()

            elif (
                mic_stream is None
                and mic_retry_index is not None
                and now >= mic_next_retry_at
            ):
                # Retry a transient open/start failure. The index is used only
                # until the next endpoint change, when it is resolved by key.
                try:
                    mic_stream = _open_microphone_stream(
                        mic_retry_index,
                        mic_spool,
                        mic_finished,
                        device_key=mic_device_key,
                        required_rate=SAMPLE_RATE,
                    )
                    mic_inventory_retry_at = None
                    print(
                        "Microphone input resumed on the selected device.",
                        flush=True
                    )
                    mic_retry_index = None
                except Exception as e:
                    mic_next_retry_at = (
                        now + MICROPHONE_RECONNECT_RETRY_SECONDS
                    )
                    print(
                        f"Microphone reconnect attempt failed: {e}",
                        flush=True
                    )
                    _post_microphone_status("Reconnecting microphone...")

    finally:
        # Stop only the microphone stream. System audio keeps its own lifecycle.
        close_current_mic()

        if system_thread is not None:
            system_thread.join(timeout=5.0)

            if system_thread.is_alive():
                print(RED + "WASAPI thread did not stop within 5 seconds." + RESET)
                audio_failed.set()

                _session_cleanup_incomplete = True
                print(
                    RED + "Restart Screen Recorder before recording again." + RESET
                )

    # The capture thread defines the final active-video duration. Wait for its
    # final timestamp before padding the microphone track to that same length.
    if mic_spool is not None and not capture_finished.wait(timeout=10.0):
        print(
            RED
            + "Capture completion was not confirmed before audio finalization."
            + RESET,
            flush=True
        )
        audio_failed.set()

    # Finish writing all system audio chunks before reading the spool.
    if loop_spool is not None:
        spool_closed = loop_spool.close()

        if not spool_closed:
            audio_failed.set()

            if loop_spool._thread.is_alive():
                _session_cleanup_incomplete = True

                print(
                    RED
                    + "System audio disk writer did not stop. "
                      "Restart Screen Recorder before recording again."
                    + RESET,
                    flush=True
                )
            else:
                print(
                    RED
                    + "System audio disk writer encountered an error. "
                      "Using the chunks that were written successfully."
                    + RESET,
                    flush=True
                )

    # Finish writing all microphone chunks before reading the spool.
    if mic_spool is not None:
        spool_closed = mic_spool.close()

        if not spool_closed:
            audio_failed.set()

            if mic_spool._thread.is_alive():
                _session_cleanup_incomplete = True

                print(
                    RED
                    + "Microphone disk writer did not stop. "
                      "Restart Screen Recorder before recording again."
                    + RESET,
                    flush=True
                )
            else:
                print(
                    RED
                    + "Microphone disk writer encountered an error. "
                      "Using the chunks that were written successfully."
                    + RESET,
                    flush=True
                )

    # Snapshot the captured audio chunks.
    with audio_lock:
        if mic_spool is not None and not mic_spool._thread.is_alive():
            mic_chunks = mic_spool
        else:
            mic_chunks = []

        if loop_spool is not None and not loop_spool._thread.is_alive():
            loop_chunks = loop_spool
        else:
            loop_chunks = list(loop_frames)

        mic_frames.clear()
        loop_frames.clear()

    if isinstance(mic_chunks, AudioChunkSpool):
        print(
            f"Microphone spool: {len(mic_chunks.chunks)} chunks, "
            f"{os.path.getsize(mic_chunks.path)} bytes",
            flush=True
        )

    if isinstance(loop_chunks, AudioChunkSpool):
        print(
            f"System audio spool: {len(loop_chunks.chunks)} chunks, "
            f"{os.path.getsize(loop_chunks.path)} bytes",
            flush=True
        )

    _log_chunk_timing("Microphone", mic_chunks)
    _log_chunk_timing("System audio", loop_chunks)

    pauses = _snapshot_pause_intervals()
    audio_storage_dir = os.path.dirname(os.path.abspath(path))

    mic = _assemble_timed_audio(
        mic_chunks,
        recording_epoch,
        pauses,
        audio_storage_dir
    )
    mic_had_samples = len(mic) > 0

    # Keep the microphone track as long as the active video timeline, even if
    # the selected mic is still disconnected at the end of the recording.
    if (
        mic_spool is not None
        and capture_finished.is_set()
        and captured_frames > 0
    ):
        # The encoder's CFR timeline ends on a complete output-frame boundary,
        # which may be up to one frame beyond capture_duration (last frame time).
        target_video_frames = max(
            1,
            int(np.ceil(capture_duration * fps_output - 1e-9))
        )
        target_video_duration = target_video_frames / fps_output
        target_mic_samples = int(round(
            target_video_duration * SAMPLE_RATE
        ))
        mic = _pad_audio_to_samples(
            mic,
            target_mic_samples,
            audio_storage_dir
        )

    del mic_chunks

    loop = _assemble_timed_audio(
        loop_chunks,
        recording_epoch,
        pauses,
        audio_storage_dir
    )
    del loop_chunks

    print(
        f"Aligned microphone: {len(mic) / SAMPLE_RATE:.2f}s, "
        f"system audio: {len(loop) / SAMPLE_RATE:.2f}s"
    )

    # Check actual captured samples before padding, so a fully silent
    # microphone still produces a warning instead of appearing healthy.
    if audio_mode in ("mic", "mic+system") and not mic_had_samples:
        print(RED + "No microphone audio was captured." + RESET)
        audio_failed.set()

    if audio_mode in ("system", "mic+system") and len(loop) == 0:

        if system_audio_interrupted.is_set():
            print(
                RED
                + "No system audio samples were available to save after "
                  "the endpoint interruption."
                + RESET
            )
        else:
            print(RED + "No system audio was captured." + RESET)
            audio_failed.set()

    audio = None
    saved_samples = 0

    try:
        if mic_had_samples and len(loop):
            if aec_final:
                print("Removing echo from microphone...", flush=True)
            else:
                print("AEC disabled; mixing the original microphone and system audio.", flush=True)

            saved_samples = _write_mixed_audio_wav(
                path,
                mic,
                loop,
                use_aec=aec_final
            )

        elif mic_had_samples:
            audio = mic

        elif len(loop):
            # Do not attenuate clean system audio by running AEC against a
            # microphone track that never captured any samples.
            audio = loop

        elif mic_spool is not None and len(mic):
            # Preserve a full-length silent microphone track if it was
            # disconnected for the entire recording.
            audio = mic

        if audio is not None and len(audio):
            saved_samples = _write_single_source_audio_wav(path, audio)

        if saved_samples == 0:
            print(RED + "No audio captured — skipping WAV write." + RESET)

            expected_system_only_interruption = (
                audio_mode == "system"
                and system_audio_interrupted.is_set()
            )

            if not expected_system_only_interruption:
                audio_failed.set()
            return

        print(
            RED + f"Saved {saved_samples / SAMPLE_RATE:.2f}s audio" + RESET
        )

    finally:
        _release_aligned_audio(mic)
        _release_aligned_audio(loop)

def audio_worker(path):
    """Run audio recording with COM initialized for PortAudio."""

    global _active_mic_spool, _active_loop_spool
    global _session_cleanup_incomplete

    com_initialized = False

    try:
        # PortAudio's Windows WASAPI backend needs COM initialized
        # on the same thread that creates and starts the audio stream.
        if os.name == "nt":

            ole32 = ctypes.windll.ole32

            ole32.CoInitializeEx.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint
            ]

            ole32.CoInitializeEx.restype = ctypes.c_long

            # COINIT_MULTITHREADED = 0
            hr = ole32.CoInitializeEx(None, 0)

            if hr in (0, 1):
                com_initialized = True

                print(
                    "Audio worker COM initialized (MTA).",
                    flush=True
                )

            elif hr == -2147417850:
                # RPC_E_CHANGED_MODE: COM was already initialized
                # on this thread using a different apartment model.
                print(
                    "Audio worker COM was already initialized.",
                    flush=True
                )

            else:
                raise RuntimeError(
                    "Could not initialize COM on audio worker: "
                    f"HRESULT 0x{hr & 0xFFFFFFFF:08X}"
                )

        # Microphone stream creation and start happen inside this call.
        record_audio(path)

    except Exception as e:

        audio_failed.set()
        audio_started.set()

        print(
            RED + f"Audio recording failed unexpectedly: {e}" + RESET,
            flush=True
        )

        traceback.print_exc()

    finally:

        # Clean up both audio spools.
        spools = (
            _active_mic_spool,
            _active_loop_spool
        )

        _active_mic_spool = None
        _active_loop_spool = None

        for spool in spools:

            if spool is None:
                continue

            if spool._thread.is_alive():
                spool.close(timeout=5.0)

            if spool._thread.is_alive():

                _session_cleanup_incomplete = True

                print(
                    RED
                    + f"{spool.label} spool cleanup is incomplete. "
                      "Restart Screen Recorder before another recording."
                    + RESET,
                    flush=True
                )

            else:
                spool.cleanup()

        # Release COM only after the microphone stream has been closed.
        if com_initialized:
            try:
                ole32.CoUninitialize()

                print(
                    "Audio worker COM released.",
                    flush=True
                )

            except Exception as e:
                print(
                    f"Audio worker COM cleanup warning: {e}",
                    flush=True
                )
        
# --------------------------------------------------------------------------
# FFmpeg helpers
# --------------------------------------------------------------------------
def find_ffmpeg():
    """Locate ffmpeg.exe next to the app, source, or on PATH."""

    compiled_info = globals().get("__compiled__")

    if compiled_info is not None:
        # In Nuitka standalone mode, bundled runtime files live in
        # python_runtime_dir (the .dist directory), not necessarily in
        # containing_dir (the directory holding that .dist directory).
        base_path = getattr(
            compiled_info,
            "python_runtime_dir",
            None
        ) or getattr(compiled_info, "containing_dir", None)
    elif getattr(sys, "frozen", False):
        base_path = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base_path = os.path.dirname(os.path.abspath(__file__))

    if not base_path:
        base_path = os.path.dirname(os.path.abspath(sys.argv[0]))

    bundled_ffmpeg = os.path.join(base_path, "ffmpeg.exe")

    if os.path.isfile(bundled_ffmpeg):
        return bundled_ffmpeg

    local = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "ffmpeg.exe"
    )

    if os.path.isfile(local):
        return local

    path = shutil.which("ffmpeg")

    if not path:
        raise FileNotFoundError(
            "ffmpeg not found. Please ensure 'ffmpeg.exe' "
            "is next to the application or available in PATH."
        )

    return path

def detect_monitor():
    """Return the selected monitor's geometry, falling back if disconnected."""

    global selected_monitor_idx

    with mss.MSS() as sct:
        idx = selected_monitor_idx

        if not (1 <= idx < len(sct.monitors)):
            idx = 1
            selected_monitor_idx = idx

            print(
                "Selected monitor is unavailable. "
                "Using the primary monitor instead.",
                flush=True
            )

            ui_post(_refresh_monitor_dropdown)

        mon = sct.monitors[idx]

    return dict(mon)

def build_record_cmd(ffmpeg_path, out_path):
    """Build FFmpeg's raw-BGR input and selected output codec command.

    Frame timestamps are converted to the constant output rate by `encode()`
    before frame bytes reach FFmpeg.
    """
    if format == ".mp4":
        vcodec = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                  "-pix_fmt", "yuv420p"]
    elif format == ".mkv":
        vcodec = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                  "-pix_fmt", "yuv420p"]
    elif format == ".mov":
        vcodec = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                  "-pix_fmt", "yuv420p"]
    elif format == ".avi":
        vcodec = ["-c:v", "mpeg4", "-qscale:v", "7", "-pix_fmt", "yuv420p"]
    elif format == ".ts":
        vcodec = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                  "-pix_fmt", "yuv420p"]
    elif format == ".flv":
        vcodec = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                  "-pix_fmt", "yuv420p", "-f", "flv"]
    elif format == ".webm":
        vcodec = ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8",
                  "-b:v", "0", "-crf", "32", "-pix_fmt", "yuv420p"]
    elif format == ".wmv":
        vcodec = ["-c:v", "wmv2", "-qscale:v", "4", "-pix_fmt", "yuv420p", "-f", "asf"]
    else:
        raise ValueError(f"Unsupported format: {format}")

    return [
    ffmpeg_path, "-y", "-loglevel", "error",

    "-f", "rawvideo",
    "-pix_fmt", "bgr24",
    "-s", f"{output_width}x{output_height}",
    "-framerate", str(fps_output),
    "-i", "pipe:0",
    "-r", str(fps_output),
    "-fps_mode", "cfr",
    *vcodec,
    out_path,
    ]

def build_compress_cmd(ffmpeg_path, in_video, in_audio, out_path, has_audio):
    """Re-encode the saved file for maximum compression.

    Returns None if the current format has no defined compression target.
    Uses slow-preset H.264 for MP4-family containers, aggressive MPEG-4 for
    AVI, etc. — always traded against save time, never against capture FPS.
    """
    if format in (".mp4", ".mkv", ".mov", ".ts", ".flv"):
        vcodec = ["-c:v", "libx264", "-preset", "slow", "-crf", "30",
                  "-pix_fmt", "yuv420p"]
        acodec = ["-c:a", "aac", "-b:a", "96k"]
    elif format == ".avi":
        vcodec = ["-c:v", "mpeg4", "-qscale:v", "12", "-pix_fmt", "yuv420p"]
        acodec = ["-c:a", "pcm_s16le"]
    elif format == ".webm":
        vcodec = ["-c:v", "libvpx-vp9", "-deadline", "good", "-cpu-used", "2",
                  "-b:v", "0", "-crf", "42", "-pix_fmt", "yuv420p"]
        acodec = ["-c:a", "libopus", "-b:a", "64k"]
    elif format == ".wmv":
        vcodec = ["-c:v", "wmv2", "-qscale:v", "8", "-pix_fmt", "yuv420p"]
        acodec = ["-c:a", "wmav2", "-b:a", "96k"]
    else:
        return None

    cmd = [ffmpeg_path, "-y", "-loglevel", "error", "-i", in_video]

    if has_audio:
        cmd += [
            "-i", in_audio,
            "-map", "0:v:0", "-map", "1:a:0",
            *vcodec,
            "-af", "aresample=async=1:min_hard_comp=0.100:first_pts=0,apad",
            *acodec,
            "-shortest",
        ]
    else:
        cmd += vcodec

    cmd.append(out_path)
    return cmd

# --------------------------------------------------------------------------
# Session (one complete recording lifecycle)
# --------------------------------------------------------------------------

def ask_keep_temp_files(tmpdir, error):
    """Ask the user whether to keep or delete temporary recording files."""
    if _session_cleanup_incomplete:
        _remove_tempdir(tmpdir)
        return
    result = {"keep": False}
    answer_received = threading.Event()

    def ask():
        try:
            result["keep"] = messagebox.askyesno(
                "Recording failed",
                f"{error}\n\n"
                "Do you want to keep the temporary recording files?\n\n"
                f"{tmpdir}",
                parent=window
            )
        except tkinter.TclError:
            # If the window is no longer available, delete the files.
            result["keep"] = False
        finally:
            answer_received.set()

    ui_post(ask)
    answer_received.wait()

    if result["keep"]:
        if tmpdir in _tempdirs:
            _tempdirs.remove(tmpdir)
        print(RED + f"Temporary recording files kept at: {tmpdir}" + RESET)
    else:
        if _remove_tempdir(tmpdir):
            print(RED + "Temporary recording files deleted." + RESET)

def _emergency_stop_session(proc, capture_thread, encode_thread, audio_thread):
    """Stop recording workers and FFmpeg after an unexpected session error."""

    # Tell all cooperative workers to stop.
    stop_event.set()
    pause_event.clear()

    capture_started = (
        capture_thread is not None and capture_thread.ident is not None
    )
    encode_started = (
        encode_thread is not None and encode_thread.ident is not None
    )
    audio_started = (
        audio_thread is not None and audio_thread.ident is not None
    )

    # 1. Stop capture first.
    # capture() sets capture_finished in its finally block.
    if capture_started:
        capture_thread.join(timeout=3.0)
    else:
        capture_finished.set()

    capture_alive = capture_started and capture_thread.is_alive()

    # Signal the encoder to drain its queue and exit,
    # even if the capture thread failed to stop.
    capture_finished.set()

    # 2. Allow audio recording to close its streams and write its WAV.
    if audio_started:
        audio_thread.join(timeout=3.0)

    # 3. If the encoder never started, close FFmpeg stdin ourselves.
    if not encode_started and proc is not None:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass

    # 4. Let the encoder drain its remaining frames and close stdin.
    if encode_started and not capture_alive:
        encode_thread.join(timeout=3.0)

    encode_alive = encode_started and encode_thread.is_alive()

    # A stuck capture or encoder can prevent FFmpeg from finishing.
    force_ffmpeg = capture_alive or encode_alive

    # 5. Wait for FFmpeg, terminating it if necessary.
    if proc is not None and proc.poll() is None:

        if not force_ffmpeg:
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                force_ffmpeg = True

        if force_ffmpeg and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass

                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass

    # 6. Give every started thread a final chance to exit.
    for thread, started in (
        (capture_thread, capture_started),
        (encode_thread, encode_started),
        (audio_thread, audio_started),
    ):
        if started:
            thread.join(timeout=1.0)

    # 7. Report whether cleanup was actually successful.
    workers_stopped = all(
        thread is None or not thread.is_alive()
        for thread in (capture_thread, encode_thread, audio_thread)
    )

    process_stopped = proc is None or proc.poll() is not None

    # Nested workers and resource-cleanup failures are tracked separately.
    # Do not report success if any of those cleanups were incomplete.
    return (
        workers_stopped
        and process_stopped
        and not _session_cleanup_incomplete
    )

def session():
    """Run one complete recording lifecycle on the session worker thread.

    Selects the monitor, resets session state, launches FFmpeg and the capture,
    encode, and audio workers, then waits for them to finish. If saving was
    requested, it muxes the temporary streams and optionally compresses the
    result before restoring the UI.
    """
    global filename, save_requested, dropped_frames, captured_frames, encoded_frames
    global capture_duration
    global monitor, capture_width, capture_height
    global output_width, output_height
    global recording, _session_cleanup_incomplete

    tmpdir = None

    # Initialize these before the try block so emergency cleanup
    # can safely access them even if startup fails halfway through.
    proc = None
    capture_thread = None
    encode_thread = None
    audio_thread = None

    power_request_active = False

    try:
        try:
            _set_recording_power_state(True)
            power_request_active = True
            print("Windows power protection enabled.")

        except Exception as e:
            print(RED + f"Could not enable Windows power protection: {e}" + RESET)

        monitor = detect_monitor()

        capture_width  = monitor["width"]
        capture_height = monitor["height"]

        output_width, output_height = _resolve_output_resolution(
            quality_final,
            monitor
        )

        print(
            f"Recording resolution: {output_width}x{output_height} "
            f"({quality_final})",
            flush=True
        )

        tmpdir     = tempfile.mkdtemp(prefix="screenrec_")
        _tempdirs.append(tmpdir)
        video_temp = os.path.join(tmpdir, "video" + format)
        audio_temp = os.path.join(tmpdir, "audio.wav")

        with audio_lock:
            mic_frames.clear()
            loop_frames.clear()
        while not Frames.empty():
            try:
                Frames.get_nowait()
            except queue.Empty:
                break
        dropped_frames = 0
        captured_frames = 0
        encoded_frames = 0
        capture_duration = 0.0
        capture_finished.clear()
        audio_failed.clear()

        try:
            ffmpeg_path = find_ffmpeg()
        except FileNotFoundError as e:
            print(RED + str(e) + RESET)

            _remove_tempdir(tmpdir)

            ui_post(lambda err=e: messagebox.showerror("FFmpeg missing", str(err)))
            return

        cmd = build_record_cmd(ffmpeg_path, video_temp)

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                bufsize=0,
                creationflags=subprocess.CREATE_NO_WINDOW
            )
        except OSError as e:
            print(RED + f"Could not start FFmpeg: {e}" + RESET)
            _remove_tempdir(tmpdir)

            ui_post(lambda err=e: messagebox.showerror(
                "FFmpeg failed to start", str(err)
            ))
            return

        capture_thread = threading.Thread(target=capture, daemon=True)
        encode_thread  = threading.Thread(target=encode, args=(proc,), daemon=True)
        audio_thread   = threading.Thread(target=audio_worker, args=(audio_temp,), daemon=True)

        audio_thread.start()

        start_time = time.perf_counter()

        capture_thread.start()
        encode_thread.start()

        if not audio_started.wait(timeout=6.0):
            print(
                "Audio initialization is still pending; "
                "video capture will continue.",
                flush=True
            )

        stop_event.wait()
        stop_time = time.perf_counter()

        # Recording has stopped. Restore normal Windows power behavior.
        if power_request_active:
            try:
                _set_recording_power_state(False)
                power_request_active = False
                print("Windows power protection released.")

            except Exception as e:
                print(
                    RED
                    + "Could not release Windows power protection "
                    f"at stop; will retry during session cleanup: {e}"
                    + RESET,
                    flush=True
                )

        elapsed = stop_time - start_time

        # Stop screen capture. It should exit shortly after stop_event is set.
        capture_thread.join(timeout=10.0)

        if capture_thread.is_alive():
            raise RuntimeError(
                "Screen capture thread did not stop within 10 seconds."
            )

        # The encoder must drain the remaining frames and close FFmpeg stdin.
        encode_thread.join(timeout=30.0)

        if encode_thread.is_alive():
            raise RuntimeError(
                "Video encoder thread did not finish within 30 seconds."
            )

        # Audio finalization includes alignment, AEC processing and WAV writing.
        # Allow extra time for longer recordings.
        audio_join_timeout = max(
            120.0,
            min(elapsed * 0.25, 900.0)
        )

        audio_thread.join(timeout=audio_join_timeout)

        if audio_thread.is_alive():
            raise RuntimeError(
                "Audio worker did not finish within "
                f"{audio_join_timeout:.0f} seconds."
            )

        # FFmpeg should exit after its input pipe has been closed.
        try:
            rc = proc.wait(timeout=30.0)

        except subprocess.TimeoutExpired as e:
            raise RuntimeError(
                "FFmpeg did not exit within 30 seconds."
            ) from e

        # Never attempt to mux a recording with zero video frames.
        if (
            encoded_frames == 0
            and not capture_failed.is_set()
            and not encoder_failed.is_set()
        ):
            print(
                RED
                + "Recording contained no video frames. "
                  "Nothing can be saved."
                + RESET,
                flush=True
            )

            _remove_tempdir(tmpdir)

            if save_requested:
                ui_post(lambda: messagebox.showwarning(
                    "Nothing to save",
                    "No video frames were captured. "
                    "Wait until screen capture has started before stopping.",
                    parent=window
                ))
            else:
                ui_post(lambda: set_status("Discarded", "#aaaaaa"))

            return

        if (
            encoded_frames <= 0
            or not os.path.isfile(video_temp)
            or os.path.getsize(video_temp) == 0
        ):
            capture_failed.set()

        if rc != 0 or encoder_failed.is_set() or capture_failed.is_set():

            # An intentional discard must never ask to keep temporary files.
            if discard_requested:
                print(RED + "Recording discarded after shutdown error." + RESET)

                _remove_tempdir(tmpdir)

                ui_post(lambda: set_status("Discarded", "#aaaaaa"))
                return

            if capture_failed.is_set():
                error = "Screen capture failed unexpectedly."
            elif encoder_failed.is_set():
                error = f"Video encoder failed. FFmpeg exited with code {rc}."
            else:
                error = f"FFmpeg exited with code {rc}"

            print(RED + error + RESET)

            ui_post(lambda: set_status("Save failed", "#ff7777"))
            ask_keep_temp_files(tmpdir, error)
            return
        
        with pause_lock:
            paused_total = pause_accum
            if pause_mark is not None:            # stopped while still paused
                paused_total += time.perf_counter() - pause_mark

        active = elapsed - paused_total
        if active > 0:
            print(RED + f"Average capture FPS: {captured_frames / active:.2f} "
                    f"(drops: {dropped_frames}, paused {paused_total:.1f}s)" + RESET)

        if not save_requested:

            if monitor_loss_save_cancelled.is_set():
                ask_keep_temp_files(
                    tmpdir,
                    "The monitor was disconnected and the Save As dialog was cancelled."
                )

            else:
                ui_post(lambda: set_status("Discarded", "#aaaaaa"))
                _remove_tempdir(tmpdir)

            return

        ui_post(lambda: set_status("Saving...", "#e5b567"))
        print(RED + "Saved:" + RESET, video_temp)

        out_path = filename + format
        have_audio = os.path.exists(audio_temp) and os.path.getsize(audio_temp) > 44
        if have_audio:
            audio_sec = (os.path.getsize(audio_temp) - 44) / (SAMPLE_RATE * CHANNELS * 2)
        else:
            audio_sec = 0.0
        print(f"audio: {audio_sec:.2f}s  video: {encoded_frames/fps_output:.2f}s")
        
        save_succeeded = False
        staging_path = None

        try:
            # Create a temporary output in the destination folder.
            # Keeping the real extension lets FFmpeg detect the container.
            output_dir = os.path.dirname(os.path.abspath(out_path))

            fd, staging_path = tempfile.mkstemp(
                prefix="screenrec_",
                suffix=f".partial{format}",
                dir=output_dir,
            )
            os.close(fd)

            # Track this staging file so failed cleanup can be retried.
            _partial_files.append(staging_path)

            compress_cmd = (
                build_compress_cmd(
                    ffmpeg_path,
                    video_temp,
                    audio_temp,
                    staging_path,
                    have_audio
                )
                if compress_final else None
            )

            if compress_cmd:
                print(RED + "Compressing (this may take a while)..." + RESET)

                try:
                    in_mb = os.path.getsize(video_temp) / (1024 * 1024)
                except OSError:
                    in_mb = None

                ui_post(lambda: (
                    window.title("Screen Recorder — Compressing..."),
                    set_status("Compressing...", "#5dade2")
                ))

                # Give compression a generous time limit based on the
                # actual recording duration, but never wait indefinitely.
                compression_timeout = max(
                    1800.0,
                    min(
                        (encoded_frames / fps_output) * 10.0,
                        14400.0
                    )
                )

                try:
                    subprocess.run(
                        compress_cmd,
                        check=True,
                        timeout=compression_timeout,
                        creationflags=subprocess.CREATE_NO_WINDOW
                    )

                except subprocess.TimeoutExpired as e:
                    raise RuntimeError(
                        "FFmpeg compression exceeded its "
                        f"{compression_timeout / 60:.0f}-minute time limit."
                    ) from e

                try:
                    out_mb = os.path.getsize(staging_path) / (1024 * 1024)

                    if in_mb is not None and in_mb > 0:
                        pct = (1 - out_mb / in_mb) * 100
                        print(
                            RED + f"Compression finished: {out_mb:.1f} MB "
                            f"({pct:.0f}% smaller)" + RESET
                        )
                    else:
                        print(
                            RED + f"Compression finished: {out_mb:.1f} MB" + RESET
                        )

                except OSError:
                    print(RED + "Compression finished" + RESET)

            elif have_audio:
                if format == ".webm":
                    acodec = ["-c:a", "libopus", "-b:a", "128k"]
                elif format == ".wmv":
                    acodec = ["-c:a", "wmav2", "-b:a", "128k"]
                elif format == ".avi":
                    acodec = ["-c:a", "pcm_s16le"]
                else:
                    acodec = ["-c:a", "aac", "-b:a", "128k"]

                merge_cmd = [
                    ffmpeg_path, "-y", "-loglevel", "error",
                    "-i", video_temp,
                    "-i", audio_temp,
                    "-map", "0:v:0",
                    "-map", "1:a:0",
                    "-c:v", "copy",
                    "-af", "aresample=async=1:min_hard_comp=0.100:first_pts=0,apad",
                    *acodec,
                    "-shortest",
                    staging_path,
                ]

                # Merging copies the video stream and processes the audio.
                # Allow time based on recording duration, but set a hard limit.
                merge_timeout = max(
                    600.0,
                    min(
                        (encoded_frames / fps_output) * 3.0,
                        3600.0
                    )
                )

                try:
                    subprocess.run(
                        merge_cmd,
                        check=True,
                        timeout=merge_timeout,
                        creationflags=subprocess.CREATE_NO_WINDOW
                    )

                except subprocess.TimeoutExpired as e:
                    raise RuntimeError(
                        "FFmpeg audio/video merging exceeded its "
                        f"{merge_timeout / 60:.0f}-minute time limit."
                    ) from e

            else:
                shutil.copy2(video_temp, staging_path)

            # Never replace the destination with an empty or missing file.
            if (
                not os.path.isfile(staging_path)
                or os.path.getsize(staging_path) == 0
            ):
                raise RuntimeError(
                    "The output file was not created correctly."
                )

            # Commit the completed recording.
            # The previous destination file remains untouched until this point.
            os.replace(staging_path, out_path)

            if staging_path in _partial_files:
                _partial_files.remove(staging_path)

            staging_path = None

            save_succeeded = True
            print(f"Final recording saved: {out_path}", flush=True)

            ui_post(lambda: (
                window.title("Screen Recorder"),
                set_status("Saved", "#70c78a")
            ))

        except Exception as e:
            # Remove only our incomplete temporary output.
            if staging_path:
                try:
                    os.remove(staging_path)

                except FileNotFoundError:
                    pass

                except OSError as cleanup_error:
                    print(
                        RED + f"Could not remove incomplete output "
                        f"{staging_path}: {cleanup_error}" + RESET
                    )

                # Unregister it only if it is actually gone.
                if not os.path.exists(staging_path):
                    if staging_path in _partial_files:
                        _partial_files.remove(staging_path)

            ui_post(lambda: (
                window.title("Screen Recorder"),
                set_status("Save failed", "#ff7777")
            ))

            print(RED + f"Save failed: {e}" + RESET)

            ui_post(lambda err=e: messagebox.showerror(
                "Save failed",
                f"Could not write {out_path}:\n{err}"
            ))

        if save_succeeded:
            _remove_tempdir(tmpdir)

            if (
                audio_failed.is_set()
                or system_audio_interrupted.is_set()
                or mic_audio_interrupted.is_set()
                or system_audio_discontinuity.is_set()
            ):

                warning_parts = []

                if mic_audio_interrupted.is_set():
                    warning_parts.append(
                        "Microphone input was disconnected or temporarily interrupted. "
                        "The missing interval was preserved as silence. The recorder "
                        "only attempts to resume the same selected microphone and does "
                        "not automatically switch to another input."
                    )

                if system_audio_interrupted.is_set():
                    warning_parts.append(
                        "System audio was interrupted because its Windows playback "
                        "endpoint became unavailable.\n\n"
                        "The recorder checked for a new default playback device and "
                        "reconnected when one was available. Any system audio already "
                        "captured was preserved. There may be missing or silent audio "
                        "during or after the interruption."
                    )
                #if system_audio_discontinuity.is_set():
                    #warning_parts.append(
                        #"WASAPI reported a data discontinuity during system-audio "
                        #"recording. A brief audio gap or timing irregularity may "
                        #"be present. The exact duration cannot be determined."
                    #)

                if audio_failed.is_set():
                    warning_parts.append(
                        "One or more selected audio sources failed or produced no audio."
                    )

                warning_parts.append(
                    "Your video was saved with the audio that was successfully captured."
                )

                warning_message = "\n\n".join(warning_parts)

                ui_post(lambda msg=warning_message: messagebox.showwarning(
                    "Audio recording issue",
                    msg,
                    parent=window
                ))
        else:
            ask_keep_temp_files(tmpdir, "The recording could not be saved.")

    # --- NEW: UNIVERSAL EXCEPTION HANDLER ---
    except Exception as e:
        print(RED + f"Unexpected error in session: {e}" + RESET)
        traceback.print_exc()

        ui_post(lambda: set_status("Save failed", "#ff7777"))

        # Emergency shutdown before touching temporary files.
        try:
            cleanup_complete = _emergency_stop_session(
                proc,
                capture_thread,
                encode_thread,
                audio_thread
            )
        except Exception as cleanup_error:
            cleanup_complete = False
            print(RED + f"Emergency cleanup failed: {cleanup_error}" + RESET)

        if not cleanup_complete:
            # Do not allow another recording with potentially active workers.
            _session_cleanup_incomplete = True

            # Preserve the temporary directory. The atexit cleanup must
            # not delete files that a surviving worker could still access.
            preserved_path = None

            if tmpdir and os.path.isdir(tmpdir):
                preserved_path = tmpdir

                if tmpdir in _tempdirs:
                    _tempdirs.remove(tmpdir)

            print(RED + "Emergency cleanup incomplete. Restart required." + RESET)

            ui_post(lambda err=e, path=preserved_path: messagebox.showerror(
                "Cleanup incomplete",
                f"An unexpected error occurred:\n{err}\n\n"
                "One or more recording workers or FFmpeg could not be stopped.\n"
                "Please restart the application before recording again."
                + (f"\n\nTemporary files preserved at:\n{path}" if path else ""),
                parent=window
            ))

        elif tmpdir and tmpdir in _tempdirs:
            # Cleanup succeeded, so it is now safe to ask about the files.
            ask_keep_temp_files(
                tmpdir,
                f"An unexpected error occurred during recording:\n{e}"
            )

        else:
            ui_post(lambda err=e: messagebox.showerror(
                "Unexpected Error",
                f"An unexpected error occurred:\n{err}"
            ))
    finally:
        if power_request_active:
            try:
                _set_recording_power_state(False)
                print("Windows power protection released.")
            except Exception as e:
                print(RED + f"Could not restore Windows power behavior: {e}" + RESET)

        recording = False
        ui_post(_ui_sync_after_session)

enumerate_audio_devices()
_native_microphone_signature = _get_native_microphone_signature()

# --------------------------------------------------------------------------
# Tkinter user interface
# --------------------------------------------------------------------------
import tkinter
print("-> tkinter", flush=True)
print("ALL IMPORTS OK", flush=True)
from tkinter import messagebox, filedialog

# A restrained dark palette with clear contrast and consistent spacing.
BG          = "#000000"
PANEL       = "#000000"
PANEL_ALT   = "#000000"
ENTRY_BG    = "#373636"
BUTTON_BG   = "#1C1C1C"
BORDER      = "#383636"
FG          = "#e8edf5"
MUTED       = "#93a2b8"
ACCENT      = "#e05262"
ACCENT_HOVER = "#c94353"
BLUE        = "#65aaf5"
AMBER       = "#e8b85f"

window = tkinter.Tk()
window.title("Screen Recorder")
window.geometry(f"{WINDOW_W}x{WINDOW_H_BASE}")
window.minsize(860, 400)
window.configure(bg=BG)
window.option_add("*Font", ("Segoe UI", 9))
window.option_add("*Menu.background", PANEL)
window.option_add("*Menu.foreground", FG)
window.option_add("*Menu.activeBackground", BLUE)
window.option_add("*Menu.activeForeground", "#ffffff")
window.option_add("*Entry.background", ENTRY_BG)
window.option_add("*Entry.foreground", FG)
window.option_add("*Entry.insertBackground", FG)
window.option_add("*Entry.selectBackground", BUTTON_BG)
window.option_add("*Entry.selectForeground", FG)


def _apply_windows_dark_titlebar():
    """Request a dark native title bar on supported Windows versions."""

    if os.name != "nt":
        return

    try:
        window.update_idletasks()
        hwnd = ctypes.c_void_p(window.winfo_id())
        enabled = ctypes.c_int(1)
        dwmapi = ctypes.WinDLL("dwmapi")
        set_attribute = dwmapi.DwmSetWindowAttribute
        set_attribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        set_attribute.restype = ctypes.c_long

        # Attribute 20 is used by current Windows 11 builds; 19 is the
        # earlier Windows 10 attribute ID.
        for attribute in (20, 19):
            result = set_attribute(
                hwnd,
                attribute,
                ctypes.byref(enabled),
                ctypes.sizeof(enabled),
            )
            if result == 0:
                break
    except Exception as e:
        print(f"Dark title-bar styling unavailable: {e}", flush=True)


_apply_windows_dark_titlebar()

# ---- thread-safe UI dispatch ----
# Tkinter is not thread-safe. Worker threads (session, encode, etc.) that
# need to pop a dialog or run Tk calls push a callable onto this queue, and
# the main thread drains it on a 50 ms tick. This is the officially safe
# pattern — no direct Tk calls from non-main threads.
_ui_queue = queue.Queue()


def ui_post(fn):
    """Thread-safe: arrange for `fn()` to run on the Tk main thread."""
    _ui_queue.put(fn)


def set_status(text, color=MUTED):
    """Update the visible recording status (call on the Tk main thread)."""
    status_label.config(text=text, fg=color)


def _pump_ui_queue():
    """Run pending UI callbacks and schedule the next queue-drain tick."""
    while True:
        try:
            fn = _ui_queue.get_nowait()
        except queue.Empty:
            break
        try:
            fn()
        except Exception as e:
            print(RED + f"UI callback error: {e}" + RESET)
    try:
        window.after(50, _pump_ui_queue)
    except tkinter.TclError:
        pass   # window destroyed — stop pumping

# ---- surface worker-thread crashes ----
# sys.excepthook only fires for the main thread. session(), capture(),
# encode(), audio_callback(), record_audio() and preview_loop() run on
# worker threads — an uncaught exception there would otherwise only hit
# stderr (invisible if launched via pythonw).
def _thread_crash(args):
    """Report uncaught worker-thread exceptions in the console and GUI."""
    try:
        print(RED + f"{args.thread.name} crashed: {args.exc_value}" + RESET)
    except Exception:
        pass
    try:
        ui_post(lambda: messagebox.showerror(
            "Background thread crashed",
            f"{args.thread.name} crashed:\n{args.exc_value}"))
    except Exception:
        pass   # window already torn down

threading.excepthook = _thread_crash

# ---- dropdown helper (styled for the dark theme) ----
def make_dropdown(parent, var, options, command, width=8):
    """Create a consistently styled native dropdown."""
    om = tkinter.OptionMenu(parent, var, *options, command=command)
    om.config(
        bg=BUTTON_BG,
        fg=FG,
        activebackground=PANEL_ALT,
        activeforeground=FG,
        disabledforeground=MUTED,
        relief="flat",
        borderwidth=0,
        highlightthickness=1,
        highlightbackground=BORDER,
        highlightcolor=BLUE,
        width=width,
        anchor="w",
        padx=8,
        pady=5,
        font=("Segoe UI", 9),
        cursor="hand2",
    )
    om["menu"].config(
        bg=PANEL,
        fg=FG,
        activebackground=BLUE,
        activeforeground="#ffffff",
        relief="flat",
        borderwidth=0,
        font=("Segoe UI", 9),
    )
    return om


def make_tool_button(parent, text, fg, command, **kw):
    """Create a compact, flat toolbar button with a large hit target."""
    bg = kw.pop("bg", BUTTON_BG)
    width = kw.pop("width", 8)
    return tkinter.Button(
        parent,
        text=text,
        font=("Segoe UI Semibold", 10),
        fg=fg,
        bg=bg,
        activebackground=(ACCENT_HOVER if bg == ACCENT else PANEL_ALT),
        activeforeground=FG,
        disabledforeground=MUTED,
        relief="flat",
        borderwidth=0,
        highlightthickness=0,
        width=width,
        padx=8,
        pady=7,
        cursor="hand2",
        command=command,
        **kw,
    )


def make_section_card(parent, title, subtitle):
    """Build a bordered settings card and return its content frame."""
    card = tkinter.Frame(
        parent,
        bg=PANEL,
        highlightbackground=BORDER,
        highlightthickness=1,
        bd=0,
    )
    heading = tkinter.Frame(card, bg=PANEL)
    heading.pack(fill="x", padx=14, pady=(10, 6))
    tkinter.Label(
        heading,
        text=title,
        bg=PANEL,
        fg=FG,
        font=("Segoe UI Semibold", 10),
        anchor="w",
    ).pack(anchor="w")
    tkinter.Label(
        heading,
        text=subtitle,
        bg=PANEL,
        fg=MUTED,
        font=("Segoe UI", 8),
        anchor="w",
    ).pack(anchor="w", pady=(1, 0))
    body = tkinter.Frame(card, bg=PANEL)
    body.pack(fill="both", expand=True, padx=14, pady=(0, 10))
    return card, body


# Header and compact recording toolbar.
header = tkinter.Frame(window, bg=BG)
header.pack(fill="x", padx=20, pady=(11, 9))

brand = tkinter.Frame(header, bg=BG)
brand.pack(side="left", fill="y")
tkinter.Label(
    brand,
    text="SCREEN RECORDER",
    bg=BG,
    fg=FG,
    font=("Segoe UI Semibold", 15),
).pack(anchor="w")
tkinter.Label(
    brand,
    text="Screen capture with synchronized audio",
    bg=BG,
    fg=MUTED,
    font=("Segoe UI", 9),
).pack(anchor="w", pady=(1, 0))

status_label = tkinter.Label(
    header,
    text="Ready",
    font=("Segoe UI Semibold", 10),
    bg=PANEL_ALT,
    fg=MUTED,
    padx=12,
    pady=5,
    bd=0,
)
status_label.pack(side="right", anchor="center")

row = tkinter.Frame(
    window,
    bg=PANEL,
    highlightbackground=BORDER,
    highlightthickness=1,
    bd=0,
)
row.pack(fill="x", padx=18, pady=(0, 10))

tkinter.Label(
    row,
    text="FILE NAME",
    bg=PANEL,
    fg=MUTED,
    font=("Segoe UI Semibold", 9),
).pack(side=tkinter.LEFT, padx=(12, 8), pady=10)

entry = tkinter.Entry(
    row,
    width=32,
    bg=ENTRY_BG,
    fg=FG,
    insertbackground=FG,
    selectbackground=BUTTON_BG,
    selectforeground=FG,
    relief="flat",
    bd=0,
    highlightthickness=1,
    highlightbackground=BORDER,
    highlightcolor=BLUE,
    font=("Segoe UI", 9),
)
entry.pack(side="left", fill="x", expand=True, padx=(0, 10), pady=9, ipady=5)

toolbar = tkinter.Frame(row, bg=PANEL)
toolbar.pack(side="right", padx=(0, 9), pady=6)

def start_record():
    """Validate the selected options, reset state, and launch a session."""
    global session_thread, recording, filename, save_requested, discard_requested
    global pause_mark, pause_accum, preview_was_on
    global compress_final, aec_final, quality_final
    global _ui_sync_done, _close_when_session_done
    global recording_epoch, mic_clock_offset

    if recording or recording_finishing:
        return

    # Don't start while the preview is switching or still shutting down.
    if (
        not preview_enabled.is_set()
        and preview_thread is not None
        and preview_thread.is_alive()
    ):
        messagebox.showwarning(
            "Preview busy",
            "The preview is still shutting down. "
            "Please wait until it finishes, then start recording."
        )
        return

    if _session_cleanup_incomplete:
        messagebox.showerror(
            "Restart required",
            "A previous recording could not be shut down completely.\n\n"
            "Please restart Screen Recorder before starting another recording."
        )
        return
    
    if not format:
        messagebox.showwarning("Format not set", "Pick a format from the dropdown.")
        return

    name = entry.get().strip()
    if not name:
        messagebox.showwarning("Missing filename", "Please enter a filename.")
        return

    try:
        find_ffmpeg()
    except FileNotFoundError as e:
        messagebox.showerror("ffmpeg missing", str(e))
        return

    filename = re.sub(r'[<>:"/\\|?*]', "_", name)
    save_requested = False
    discard_requested = False
    stop_event.clear()
    pause_event.clear()
    audio_started.clear()
    capture_ready.clear()
    capture_paused.clear()
    capture_initialized.clear()
    system_ready.clear()
    system_audio_interrupted.clear()
    mic_audio_interrupted.clear()
    encoder_failed.clear()
    capture_failed.clear()
    monitor_lost_event.clear()
    monitor_loss_save_cancelled.clear()
    system_audio_discontinuity.clear()
    with pause_lock:
        pause_accum = 0.0
        pause_mark = None
        pause_intervals.clear()

    recording_epoch = None
    mic_clock_offset = None

    preview_was_on = preview_enabled.is_set()
    if preview_was_on:
        toggle_preview()

        if preview_thread is not None and preview_thread.is_alive():
            messagebox.showerror(
                "Preview still running",
                "The preview could not stop properly. Please try again."
            )
            return

    pause_btn.config(state="normal", text="⏸",font=("Arial", 14), fg=ACCENT,
                   bg=BUTTON_BG, activebackground=PANEL_ALT, activeforeground=FG,
                   relief="flat")

    compress_final = compress_var.get()
    aec_final = aec_var.get()
    quality_final = quality_var.get()

    _ui_sync_done = False
    _close_when_session_done = False

    _set_recording_options_enabled(False)

    recording = True
    set_status("Recording", ACCENT)
    session_thread = threading.Thread(target=session, daemon=True)
    session_thread.start()

def _handle_monitor_disconnect():
    """Automatically stop and offer to save when the recorded monitor vanishes."""

    if not monitor_lost_event.is_set():
        return

    if not recording or recording_finishing:
        return

    messagebox.showwarning(
        "Monitor disconnected",
        "The monitor being recorded was disconnected.\n\n"
        "Recording will stop. You can now save the video.",
        parent=window
    )

    stop_recording(auto_save=True)

def stop_recording(close_when_done=False, auto_save=False):
    """Pause first, then let the user save, discard, or resume."""
    global recording, filename, save_requested, discard_requested
    global recording_finishing, _close_when_session_done
    global pause_mark, pause_accum

    if not recording or recording_finishing:
        return False

    # Remember whether the user had already paused the recording.
    was_already_paused = pause_event.is_set()

    # Pause before displaying any dialogs.
    if not was_already_paused:
        toggle_pause()

    # Wait until capture confirms it has stopped supplying frames.
    if (
        capture_initialized.is_set()
        and not capture_paused.wait(timeout=2.0)
    ):
        if not was_already_paused:
            toggle_pause()

        print("[Stop] Could not confirm that capture paused.")
        return False

    # Do not finish a recording before its first video frame exists.
    no_video_frame_yet = (
        not capture_ready.is_set()
        and not capture_failed.is_set()
    )

    if no_video_frame_yet:
        if auto_save or close_when_done:
            # There is no usable recording to save. Safely discard it.
            choice = False

            if auto_save:
                messagebox.showwarning(
                    "Nothing to save",
                    "The monitor disconnected before the first video "
                    "frame was captured. There is no recording to save.",
                    parent=window
                )

        else:
            # Resume capture and let the user try Stop again.
            if pause_event.is_set():
                toggle_pause()

            messagebox.showwarning(
                "Recording is starting",
                "The first video frame has not been captured yet.\n\n"
                "Recording has been resumed. Wait until screen capture "
                "begins, then press Stop again.",
                parent=window
            )
            return False

    elif auto_save:
        # Monitor loss requires stopping; do not offer Continue Recording.
        choice = True

    else:
        choice = messagebox.askyesnocancel(
            "Stop recording",
            "What would you like to do with this recording?\n\n"
            "Yes: Save the recording\n"
            "No: Discard the recording\n"
            "Cancel: Continue recording",
            parent=window,
        )

    # Cancel: resume only if recording was previously running.
    if choice is None:
        if not was_already_paused:
            toggle_pause()
        return False

    if choice:
        save_path = filedialog.asksaveasfilename(
            parent=window,
            title="Save recording",
            initialfile=entry.get().strip() or "recording",
            defaultextension=format,
            filetypes=[
                (f"{format[1:].upper()} video", f"*{format}"),
                ("All files", "*.*"),
            ],
        )

        if not save_path:

            if auto_save:
                # The monitor is gone, so recording cannot resume.
                # Preserve the temporary files and ask whether to keep them.
                monitor_loss_save_cancelled.set()
                save_requested = False
                discard_requested = False
                final_status = "Finalizing..."

            else:
                # Normal Save As cancellation resumes recording.
                if not was_already_paused:
                    toggle_pause()
                return False

        else:
            filename = os.path.splitext(save_path)[0]
            save_requested = True
            discard_requested = False
            final_status = "Finalizing..."

    else:
        save_requested = False
        discard_requested = True
        final_status = "Discarding..."

    # Finish the final pause interval before ending the timeline.
    with pause_lock:
        if pause_mark is not None:
            pause_end = time.perf_counter()

            pause_intervals.append((pause_mark, pause_end))
            pause_accum += pause_end - pause_mark
            pause_mark = None

    # Capture and audio are already paused. Now end the session.
    stop_event.set()
    pause_event.clear()

    recording = False
    recording_finishing = True
    _close_when_session_done = close_when_done

    set_status(final_status, AMBER)

    pause_btn.config(
        state="disabled",
        text="⏸",
        font=("Arial", 14),
        fg=ACCENT,
        bg=BUTTON_BG,
        activebackground=PANEL_ALT,
        activeforeground=FG,
        relief="flat",
    )

    _poll_session_done()
    return True

def _ui_sync_after_session():
    """Restore the UI once the session worker has completely finished."""
    global recording_finishing, preview_was_on
    global _ui_sync_done, _close_when_session_done

    if _ui_sync_done:
        return

    _ui_sync_done = True
    recording_finishing = False

    if pause_btn["state"] == "normal":
        pause_btn.config(
            state="disabled",
            text="⏸",
            fg=ACCENT,
            bg=BUTTON_BG,
            activebackground=PANEL_ALT,
            activeforeground=FG,
            relief="flat"
        )

    _set_recording_options_enabled(True)

    # Reapply mode-specific state: system-only mode must keep the mic
    # dropdown disabled after the general recording controls are re-enabled.
    on_audio_source_selected(audio_var.get())

    if _session_cleanup_incomplete and not _close_when_session_done:
        messagebox.showwarning(
            "Restart required",
            "A recording capture worker could not shut down completely.\n\n"
            "The current recording may still have been saved, but "
            "you must restart Screen Recorder before recording again.",
            parent=window
        )

    # Fix status when recording fails to start.
    if status_label.cget("text") in ("Recording", "Finalizing..."):
        set_status("Ready", "#aaaaaa")

    # Close only after the session has completely finished.
    if _close_when_session_done:
        _close_when_session_done = False
        preview_was_on = False
        preview_enabled.clear()
        window.destroy()
        return

    if preview_was_on and not preview_enabled.is_set():
        if not _session_cleanup_incomplete:
            toggle_preview()

    preview_was_on = False

def _poll_session_done():
    """Non-blocking wait for session_thread to drain — keeps Tk responsive
    while ffmpeg finishes the merge."""
    if session_thread and session_thread.is_alive():
        window.after(50, _poll_session_done)
        return
    _ui_sync_after_session()

def close_app():
    """Close safely, asking whether to save or discard an active recording."""
    global _close_when_session_done

    if recording:
        stop_recording(close_when_done=True)
        return

    if recording_finishing:
        _close_when_session_done = True
        preview_enabled.clear()
        return

    if session_thread is not None and session_thread.is_alive():
        _close_when_session_done = True
        preview_enabled.clear()
        return

    preview_enabled.clear()

    if preview_thread is not None and preview_thread.is_alive():
        preview_thread.join(timeout=2.0)

    if preview_thread is not None and preview_thread.is_alive():
        window.after(100, _wait_for_preview_and_close)
        return

    window.destroy()


def _wait_for_preview_and_close():
    if preview_thread is not None and preview_thread.is_alive():
        window.after(100, _wait_for_preview_and_close)
    else:
        window.destroy()


window.protocol("WM_DELETE_WINDOW", close_app)

def toggle_pause():
    """Pause or resume capture and audio while excluding the pause interval."""
    global pause_mark, pause_accum
    if not recording:
        return
    with pause_lock:

        if pause_event.is_set():
            resume_time = time.perf_counter()

            if pause_mark is not None:
                pause_intervals.append((pause_mark, resume_time))
                pause_accum += resume_time - pause_mark
                pause_mark = None

            pause_event.clear()
            capture_paused.clear()

            pause_btn.config(text="⏸",font=("Arial", 14), fg=ACCENT,
               bg=BUTTON_BG, activebackground=PANEL_ALT, activeforeground=FG,
               relief="flat")
            set_status("Recording", ACCENT)
            print("resumed")
        else:
            pause_mark = time.perf_counter()
            pause_event.set()
            pause_btn.config(text="▶", font=("Arial", 14), fg=ACCENT,
               bg=BUTTON_BG, activebackground=PANEL_ALT, activeforeground=FG,
               relief="flat")
            set_status("Paused", AMBER)
            print("paused")


make_tool_button(
    toolbar, "●  Record", "#ffffff", start_record,
    bg=ACCENT, width=10
).pack(side="left", padx=(0, 5))

pause_btn = make_tool_button(
    toolbar, "Ⅱ", FG, toggle_pause, state="disabled", width=4
)
pause_btn.pack(side="left", padx=5)

make_tool_button(
    toolbar, "■  Stop", FG, stop_recording, width=8
).pack(side="left", padx=5)

make_tool_button(
    toolbar, "◉  Preview", BLUE, toggle_preview, width=10
).pack(side="left", padx=(5, 0))

# The window title-bar close button is handled by WM_DELETE_WINDOW below.

# Two settings cards keep video and audio controls visually separate.
settings_row = tkinter.Frame(window, bg=BG)
settings_row.pack(fill="both", expand=True, padx=18, pady=(0, 9))
settings_row.grid_columnconfigure(0, weight=1, uniform="settings")
settings_row.grid_columnconfigure(1, weight=1, uniform="settings")

video_card, video_body = make_section_card(
    settings_row,
    "VIDEO & OUTPUT",
    "Choose the recording format, resolution and display.",
)
video_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

audio_card, audio_body = make_section_card(
    settings_row,
    "AUDIO INPUT",
    "Choose which sound sources are included.",
)
audio_card.grid(row=0, column=1, sticky="nsew", padx=(6, 0))

input_frame = tkinter.Frame(video_body, bg=PANEL)
input_frame.pack(fill="both", expand=True)

FORMAT_MAP = {
    "MP4":  ".mp4",
    "MKV":  ".mkv",
    "MOV":  ".mov",
    "AVI":  ".avi",
    "TS":   ".ts",
    "FLV":  ".flv",
    "WEBM": ".webm",
    "WMV":  ".wmv",
}
QUALITY_MAP = {
    "Native": None,
    "8K": (7680, 4320),
    "6K": (6144, 3456),
    "5K": (5120, 2880),
    "4K": (3840, 2160),
    "1440p": (2560, 1440),
    "1080p": (1920, 1080),
    "720p": (1280, 720),
    "480p": (854, 480), 
}

format_var  = tkinter.StringVar(master=window, value="MP4")
quality_var = tkinter.StringVar(master=window, value="Native")

def on_format_selected(value):
    """Update the output container selected in the format dropdown."""
    global format
    format = FORMAT_MAP[value]

def _resolve_output_resolution(selection, monitor_info):
    """Resolve a preset or the selected monitor's native dimensions."""

    if selection == "Native":
        width = int(monitor_info["width"])
        height = int(monitor_info["height"])
    else:
        width, height = QUALITY_MAP[selection]

    # All current output codecs use yuv420p, which requires even dimensions.
    # Round unusual odd-sized monitor resolutions down by one pixel.
    width = max(2, int(width) // 2 * 2)
    height = max(2, int(height) // 2 * 2)

    return width, height

def on_quality_selected(value):
    """Update preset dimensions; native dimensions are resolved at recording start."""
    global output_width, output_height

    if value == "Native":
        return

    output_width, output_height = QUALITY_MAP[value]

video_fields = tkinter.Frame(input_frame, bg=PANEL)
video_fields.pack(fill="x")
video_fields.grid_columnconfigure(0, weight=1, uniform="video_fields")
video_fields.grid_columnconfigure(1, weight=1, uniform="video_fields")

format_field = tkinter.Frame(video_fields, bg=PANEL)
format_field.grid(row=0, column=0, sticky="ew", padx=(0, 8))
tkinter.Label(
    format_field, text="FORMAT", bg=PANEL, fg=MUTED,
    font=("Segoe UI Semibold", 8),
).pack(anchor="w", pady=(0, 4))
format_dropdown = make_dropdown(
    format_field, format_var, list(FORMAT_MAP), on_format_selected, width=15
)
format_dropdown.pack(fill="x")

quality_field = tkinter.Frame(video_fields, bg=PANEL)
quality_field.grid(row=0, column=1, sticky="ew", padx=(8, 0))
tkinter.Label(
    quality_field, text="RESOLUTION", bg=PANEL, fg=MUTED,
    font=("Segoe UI Semibold", 8),
).pack(anchor="w", pady=(0, 4))
quality_dropdown = make_dropdown(
    quality_field, quality_var, list(QUALITY_MAP), on_quality_selected, width=15
)
quality_dropdown.pack(fill="x")

# Optional post-recording compression stays with the video settings.
compress_var = tkinter.BooleanVar(master=window, value=False)
compress_checkbutton = tkinter.Checkbutton(
    input_frame,
    text="Compress output (smaller file, slower save)",
    variable=compress_var,
    bg=PANEL,
    fg=FG,
    selectcolor=BUTTON_BG,
    activebackground=PANEL,
    activeforeground=FG,
    disabledforeground=MUTED,
    font=("Segoe UI", 9),
    padx=0,
    pady=5,
    bd=0,
    highlightthickness=0,
    cursor="hand2",
)
compress_checkbutton.pack(anchor="w", pady=(6, 0))

# AEC is created inside the audio card; it remains disabled by default.
aec_var = tkinter.BooleanVar(master=window, value=False)
aec_checkbutton = tkinter.Checkbutton(
    audio_body,
    text="Echo cancellation (AEC)",
    variable=aec_var,
    bg=PANEL,
    fg=FG,
    selectcolor=BUTTON_BG,
    activebackground=PANEL,
    activeforeground=FG,
    disabledforeground=MUTED,
    font=("Segoe UI Semibold", 9),
    padx=0,
    pady=5,
    bd=0,
    highlightthickness=0,
    cursor="hand2",
)
aec_checkbutton.pack(anchor="w", padx=14, pady=(0, 1))
tkinter.Label(
    audio_body,
    text="Uses system audio as a reference to reduce speaker echo.",
    bg=PANEL,
    fg=MUTED,
    font=("Segoe UI", 8),
    wraplength=390,
    justify="left",
).pack(anchor="w", padx=14, pady=(0, 8))

# apply the defaults immediately so `format` and `quality_set` are initialized
on_format_selected(format_var.get())
on_quality_selected(quality_var.get())

# --------------------------------------------------------------------------
# Monitor and audio-source selection
# --------------------------------------------------------------------------
def _list_monitors():
    """Return connected physical monitors with their mss indices."""
    with mss.MSS() as sct:
        return [(i, m) for i, m in enumerate(sct.monitors) if i > 0]

def _monitor_signature(entries):
    """Create a comparable description of the connected monitors."""
    return tuple(
        (
            i,
            m["left"],
            m["top"],
            m["width"],
            m["height"]
        )
        for i, m in entries
    )

_monitor_entries = _list_monitors()
_monitor_signature_cache = _monitor_signature(_monitor_entries)
if _monitor_entries:
    MONITOR_LABELS = [f"Monitor {i} ({m['width']}x{m['height']})"
                      for i, m in _monitor_entries]
else:
    MONITOR_LABELS = ["Monitor 1 (unknown)"]

monitor_var = tkinter.StringVar(master=window,
                                value=MONITOR_LABELS[0])

def on_monitor_selected(value):
    """Update the recording monitor and switch the preview if it is active."""
    global selected_monitor_idx
    try:
        n = int(value.split()[1])
    except (IndexError, ValueError):
        return
    if n == selected_monitor_idx:
        return
    selected_monitor_idx = n

monitor_frame = tkinter.Frame(input_frame, bg=PANEL)
monitor_frame.pack(fill="x", pady=(8, 0))
tkinter.Label(
    monitor_frame,
    text="MONITOR",
    bg=PANEL,
    fg=MUTED,
    font=("Segoe UI Semibold", 8),
).pack(anchor="w", pady=(0, 4))
monitor_dropdown = make_dropdown(
    monitor_frame, monitor_var, MONITOR_LABELS,
    on_monitor_selected, width=34
)
monitor_dropdown.pack(fill="x")

def _refresh_monitor_dropdown(monitor_entries=None):
    """Refresh monitor choices after a display is connected or disconnected."""

    global _monitor_entries, MONITOR_LABELS
    global selected_monitor_idx, _monitor_signature_cache

    if monitor_entries is None:
        try:
            monitor_entries = _list_monitors()
        except Exception as e:
            print(
                f"Monitor dropdown refresh failed: {e}",
                flush=True
            )
            return

    _monitor_entries = list(monitor_entries)
    _monitor_signature_cache = _monitor_signature(_monitor_entries)

    if not _monitor_entries:
        return

    connected_indices = [i for i, _ in _monitor_entries]

    # If the previously selected monitor disappeared, select the first
    # available monitor.
    if selected_monitor_idx not in connected_indices:
        old_index = selected_monitor_idx
        selected_monitor_idx = connected_indices[0]

        print(
            f"Selected monitor {old_index} is unavailable. "
            f"Selected monitor {selected_monitor_idx} instead.",
            flush=True
        )

    MONITOR_LABELS = [
        f"Monitor {i} ({m['width']}x{m['height']})"
        for i, m in _monitor_entries
    ]

    menu = monitor_dropdown["menu"]
    menu.delete(0, "end")

    for label in MONITOR_LABELS:
        menu.add_command(
            label=label,
            command=tkinter._setit(
                monitor_var, label, on_monitor_selected
            )
        )

    selected_label = next(
        (
            f"Monitor {i} ({m['width']}x{m['height']})"
            for i, m in _monitor_entries
            if i == selected_monitor_idx
        ),
        MONITOR_LABELS[0]
    )

    monitor_var.set(selected_label)

_monitor_poll_last_error = 0.0

def _poll_monitor_changes():
    """Refresh the monitor dropdown independently of the preview thread."""

    global _monitor_poll_last_error

    now = time.monotonic()

    try:
        current_entries = _list_monitors()

    except Exception as e:
        if now - _monitor_poll_last_error >= 5.0:
            print(
                f"Monitor polling failed: {e}",
                flush=True
            )
            _monitor_poll_last_error = now

    else:
        current_signature = _monitor_signature(current_entries)

        if (
            current_signature != _monitor_signature_cache
            and not recording
            and not recording_finishing
        ):
            print(
                "Monitor configuration changed. Refreshing dropdown.",
                flush=True
            )

            _refresh_dxcam_inventory()

            _refresh_monitor_dropdown(current_entries)

    try:
        window.after(1000, _poll_monitor_changes)
    except tkinter.TclError:
        pass

# --------------------------------------------------------------------------
# Audio source and microphone selection
# --------------------------------------------------------------------------

# The first item is the default selection.
AUDIO_MODE_OPTIONS = [
    ("Microphone + System audio", "mic+system"),
    ("Microphone", "mic"),
    ("System audio", "system"),
]

AUDIO_MODE_LABELS = [
    label for label, _ in AUDIO_MODE_OPTIONS
]

audio_var = tkinter.StringVar(
    master=window,
    value=AUDIO_MODE_LABELS[0]
)

# Build the microphone dropdown separately.
MICROPHONE_LABELS = [
    label for _, label, _ in microphone_devices
]

if not MICROPHONE_LABELS:
    MICROPHONE_LABELS = ["No microphone available"]

default_microphone_label = next(
    (
        label
        for device_idx, label, _key in microphone_devices
        if device_idx == selected_mic_idx
    ),
    MICROPHONE_LABELS[0]
    if microphone_devices
    else "No microphone available"
)

microphone_var = tkinter.StringVar(
    master=window,
    value=default_microphone_label
)


def on_microphone_selected(value):
    """Select a microphone by stable identity, not only its PortAudio index."""

    global selected_mic_idx, selected_mic_key

    selected_mic_idx = None
    selected_mic_key = None

    for device_idx, label, key in microphone_devices:
        if label == value:
            selected_mic_idx = device_idx
            selected_mic_key = key
            return


def on_audio_source_selected(value):
    """Select microphone, system audio, or both."""

    global audio_mode

    audio_mode = next(
        (
            mode
            for label, mode in AUDIO_MODE_OPTIONS
            if label == value
        ),
        "mic+system"
    )

    # Microphone selection is irrelevant in system-only mode.
    mic_state = (
        "normal"
        if audio_mode in ("mic", "mic+system")
        and any(idx is not None for idx, _label, _key in microphone_devices)
        else "disabled"
    )

    microphone_dropdown.configure(state=mic_state)

    # Echo cancellation needs the system-audio reference signal, so it only
    # applies in combined microphone + system-audio mode.
    aec_state = "normal" if audio_mode == "mic+system" else "disabled"
    aec_checkbutton.configure(state=aec_state)


audio_frame = tkinter.Frame(audio_body, bg=PANEL)
audio_frame.pack(fill="both", expand=True, padx=14, pady=(0, 7))

audio_source_field = tkinter.Frame(audio_frame, bg=PANEL)
audio_source_field.pack(fill="x", pady=(0, 8))
tkinter.Label(
    audio_source_field,
    text="AUDIO SOURCE",
    bg=PANEL,
    fg=MUTED,
    font=("Segoe UI Semibold", 8),
).pack(anchor="w", pady=(0, 4))
audio_dropdown = make_dropdown(
    audio_source_field,
    audio_var,
    AUDIO_MODE_LABELS,
    on_audio_source_selected,
    width=34,
)
audio_dropdown.pack(fill="x")

microphone_field = tkinter.Frame(audio_frame, bg=PANEL)
microphone_field.pack(fill="x", pady=(0, 5))
tkinter.Label(
    microphone_field,
    text="MICROPHONE DEVICE",
    bg=PANEL,
    fg=MUTED,
    font=("Segoe UI Semibold", 8),
).pack(anchor="w", pady=(0, 4))
microphone_dropdown = make_dropdown(
    microphone_field,
    microphone_var,
    MICROPHONE_LABELS,
    on_microphone_selected,
    width=34,
)
microphone_dropdown.pack(fill="x")


# Apply the initial microphone and audio-source selections.
on_microphone_selected(microphone_var.get())
on_audio_source_selected(audio_var.get())

# --------------------------------------------------------------------------
# Automatic microphone hot-plug detection
# --------------------------------------------------------------------------

_audio_device_signature = tuple(
    (key, label)
    for _, label, key in microphone_devices
)


def _poll_audio_device_changes():

    global microphone_devices
    global selected_mic_idx, selected_mic_key, default_mic_idx
    global _audio_device_signature
    global _native_microphone_signature

    # Never refresh PortAudio while a recording session is active.
    if (
        not recording
        and not recording_finishing
        and not (
            session_thread is not None
            and session_thread.is_alive()
        )
    ):

        native_signature = _get_native_microphone_signature()

        # Only refresh PortAudio when Windows reports an actual change.
        if (
            native_signature is not None
            and (
                native_signature != _native_microphone_signature
                or microphone_inventory_dirty.is_set()
            )
        ):

            if _refresh_portaudio_device_list():

                # Now query PortAudio's newly initialized device inventory.
                new_devices, new_default = _scan_microphones()

                # Keep the selected microphone identity even while it is
                # disconnected. Do not silently change the user's selection.
                old_selected_key = selected_mic_key

                microphone_devices = list(new_devices)
                default_mic_idx = new_default

                # Update signatures using real devices only (not the UI placeholder).
                _native_microphone_signature = native_signature
                microphone_inventory_dirty.clear()
                _audio_device_signature = tuple(
                    (key, label)
                    for _, label, key in new_devices
                )

                selected_entry = _find_microphone_by_key(
                    new_devices,
                    old_selected_key
                )

                if selected_entry is not None:
                    selected_mic_idx = selected_entry[0]
                    selected_mic_key = selected_entry[2]
                    selected_label = selected_entry[1]

                elif old_selected_key is not None:
                    selected_mic_idx = None
                    selected_mic_key = old_selected_key
                    selected_label = f"{old_selected_key[1]} (disconnected)"
                    microphone_devices.append((
                        None,
                        selected_label,
                        old_selected_key
                    ))

                else:
                    selected_entry = next(
                        (
                            item
                            for item in new_devices
                            if item[0] == default_mic_idx
                        ),
                        new_devices[0] if new_devices else None
                    )

                    if selected_entry is not None:
                        selected_mic_idx = selected_entry[0]
                        selected_mic_key = selected_entry[2]
                        selected_label = selected_entry[1]
                    else:
                        selected_mic_idx = None
                        selected_mic_key = None
                        selected_label = "No microphone available"

                # Rebuild the microphone dropdown. A disconnected selection is
                # visible but disabled; available devices remain user-selectable.
                menu = microphone_dropdown["menu"]
                menu.delete(0, "end")

                for idx, label, key in microphone_devices:

                    menu.add_command(
                        label=label,
                        state=("normal" if idx is not None else "disabled"),
                        command=tkinter._setit(
                            microphone_var,
                            label,
                            on_microphone_selected
                        )
                    )

                microphone_var.set(selected_label)

                # Update the enabled/disabled state.
                on_audio_source_selected(audio_var.get())

                print(
                    "Microphone device list refreshed:",
                    [label for _, label, _ in microphone_devices],
                    flush=True
                )

    try:
        window.after(3000, _poll_audio_device_changes)
    except tkinter.TclError:
        pass

def _set_recording_options_enabled(enabled):
    """Prevent settings and filename changes during recording/finalization."""

    state = "normal" if enabled else "disabled"

    for widget in (
        entry,
        format_dropdown,
        quality_dropdown,
        aec_checkbutton,
        compress_checkbutton,
        monitor_dropdown,
        audio_dropdown,
        microphone_dropdown,
    ):
        widget.configure(state=state)

# --------------------------------------------------------------------------
# Embedded preview widget
# --------------------------------------------------------------------------
preview_container = tkinter.Frame(
    window,
    bg=ENTRY_BG,
    width=PREVIEW_W,
    height=PREVIEW_H,
    highlightbackground=BORDER,
    highlightthickness=1,
    bd=0,
)
preview_container.pack_propagate(False)
preview_label = tkinter.Label(preview_container, bg=ENTRY_BG, bd=0)
preview_label.pack(fill="both", expand=True)

preview_photo = None                       # keep reference so PhotoImage isn't GC'd


def update_preview():
    """Runs on the Tk main thread ~33 times/sec; pushes frames to the label."""
    global preview_photo

    if not preview_enabled.is_set():
        if preview_photo is not None:
            preview_photo = None
            preview_label.config(image="")
    else:
        with preview_frame_lock:
            frame = preview_frame
        if frame is not None:
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            img = Image.fromarray(rgb)
            preview_photo = ImageTk.PhotoImage(img)
            preview_label.config(image=preview_photo)

    window.after(30, update_preview)


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------
# Start the preview refresh and UI callback pump before entering Tk mainloop.
_poll_monitor_changes()
_poll_audio_device_changes()
update_preview()
_pump_ui_queue()

try:
    window.mainloop()
except Exception:
    traceback.print_exc()