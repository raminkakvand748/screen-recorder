"""Screen capture and video encoding threads (DXcam + ffmpeg rawvideo pipe)."""
import queue
import time

import audio
import monitors
import preview
import state
import ui


def capture():
    # Deferred: cv2 is only needed while recording.
    import cv2
    last_frame_time = 0.0
    camera = None
    selected_monitor_signature = (
        state.monitor["left"],
        state.monitor["top"],
        state.monitor["width"],
        state.monitor["height"]
    )
    last_monitor_check = 0.0
    last_monitor_error_log = 0.0
    try:
        device_idx, output_idx = preview._get_dxcam_target_for_monitor(
            state.monitor
        )
        camera = preview._get_preview_camera(device_idx, output_idx)
        if camera is None:
            raise RuntimeError("Could not initialize DXcam.")
        camera.start(
            target_fps=int(round(state.fps)),
            video_mode=True
        )
        state.capture_paused.clear()
        state.capture_initialized.set()
        first_frame_deadline = time.monotonic() + 20.0
        first_frame_pause_started = None
        frame_interval = 1.0 / state.fps
        next_frame_time = time.perf_counter()
        while not state.stop_event.is_set():
            now = time.monotonic()
            if now - last_monitor_check >= 0.5:
                last_monitor_check = now
                try:
                    available_monitors = monitors._list_monitors()
                except Exception:
                    if now - last_monitor_error_log >= 5.0:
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
                        state.monitor_lost_event.set()
                        with state.pause_lock:
                            if not state.pause_event.is_set():
                                state.pause_mark = time.perf_counter()
                                state.pause_event.set()
                        state.capture_paused.set()
                        ui.ui_post(ui._handle_monitor_disconnect)
                        break
            if state.pause_event.is_set():
                if (
                    not state.capture_ready.is_set()
                    and first_frame_pause_started is None
                ):
                    first_frame_pause_started = time.monotonic()
                state.capture_paused.set()
                next_frame_time = time.perf_counter()
                time.sleep(0.02)
                continue
            if first_frame_pause_started is not None:
                first_frame_deadline += (
                    time.monotonic() - first_frame_pause_started
                )
                first_frame_pause_started = None
            state.capture_paused.clear()
            frame = camera.grab()
            if frame is None:
                if (
                    not state.capture_ready.is_set()
                    and time.monotonic() >= first_frame_deadline
                ):
                    raise RuntimeError(
                        "DXcam did not provide the first frame "
                        "within 20 seconds."
                    )
                time.sleep(0.005)
                continue
            frame_perf = time.perf_counter()
            if state.pause_event.is_set():
                state.capture_paused.set()
                continue
            if (frame.shape[1], frame.shape[0]) != (
                state.output_width, state.output_height
            ):
                frame = cv2.resize(
                    frame,
                    (state.output_width, state.output_height),
                    interpolation=cv2.INTER_LINEAR
                )
            if state.pause_event.is_set():
                state.capture_paused.set()
                continue
            if state.recording_epoch is None:
                state.recording_epoch = frame_perf
                frame_time = 0.0
            else:
                with state.pause_lock:
                    pauses = tuple(state.pause_intervals)
                frame_time = audio._active_time_from_perf(
                    frame_perf,
                    state.recording_epoch,
                    pauses
                )
            last_frame_time = frame_time
            try:
                state.Frames.put_nowait((frame, frame_time))
            except queue.Full:
                state.dropped_frames += 1
            else:
                state.captured_frames += 1
                state.capture_ready.set()
            next_frame_time += frame_interval
            delay = next_frame_time - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                next_frame_time = (
                    time.perf_counter() + frame_interval
                )
    except Exception:
        state.capture_failed.set()
        state.stop_event.set()
    finally:
        state.capture_paused.set()
        if camera is not None:
            try:
                camera.stop()
            except Exception:
                state._session_cleanup_incomplete = True
        if state.recording_epoch is not None:
            state.capture_duration = audio._active_time_from_perf(
                time.perf_counter(),
                state.recording_epoch,
                audio._snapshot_pause_intervals()
            )
        else:
            state.capture_duration = 0.0
        state.capture_finished.set()
def encode(proc):
    current_bytes = None
    next_output_time = 0.0
    output_interval = 1.0 / state.fps_output
    def write_frame(data):
        proc.stdin.write(data)
        state.encoded_frames += 1
    try:
        while not state.capture_finished.is_set() or not state.Frames.empty():
            try:
                frame, frame_time = state.Frames.get(timeout=0.1)
            except queue.Empty:
                continue
            # Serialise each new frame once; duplicate output frames
            # reuse the same bytes instead of re-copying the array.
            if current_bytes is None:
                current_bytes = frame.tobytes()
                write_frame(current_bytes)
                next_output_time = output_interval
                continue
            while next_output_time < frame_time:
                write_frame(current_bytes)
                next_output_time += output_interval
            current_bytes = frame.tobytes()
        if current_bytes is not None:
            while next_output_time < state.capture_duration:
                write_frame(current_bytes)
                next_output_time += output_interval
    except Exception:
        state.encoder_failed.set()
        state.stop_event.set()
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass