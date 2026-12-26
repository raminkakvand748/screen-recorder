"""Recording session orchestration: runs capture/encode/audio and saves output."""
import ctypes
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import tkinter
from tkinter import messagebox

import audio
import capture
import ffmpeg
import monitors
import state
import temp_files
import ui

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
def _set_recording_power_state(enabled):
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
def ask_keep_temp_files(tmpdir, error):
    if state._session_cleanup_incomplete:
        temp_files._remove_tempdir(tmpdir)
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
                parent=ui.window
            )
        except tkinter.TclError:
            result["keep"] = False
        finally:
            answer_received.set()
    ui.ui_post(ask)
    answer_received.wait()
    if result["keep"]:
        if tmpdir in temp_files._tempdirs:
            temp_files._tempdirs.remove(tmpdir)
    else:
        if temp_files._remove_tempdir(tmpdir):
            pass
def _emergency_stop_session(proc, capture_thread, encode_thread, audio_thread):
    state.stop_event.set()
    state.pause_event.clear()
    capture_started = (
        capture_thread is not None and capture_thread.ident is not None
    )
    encode_started = (
        encode_thread is not None and encode_thread.ident is not None
    )
    audio_started = (
        audio_thread is not None and audio_thread.ident is not None
    )
    if capture_started:
        capture_thread.join(timeout=3.0)
    else:
        state.capture_finished.set()
    capture_alive = capture_started and capture_thread.is_alive()
    state.capture_finished.set()
    if audio_started:
        audio_thread.join(timeout=3.0)
    if not encode_started and proc is not None:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
    if encode_started and not capture_alive:
        encode_thread.join(timeout=3.0)
    encode_alive = encode_started and encode_thread.is_alive()
    force_ffmpeg = capture_alive or encode_alive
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
    for thread, started in (
        (capture_thread, capture_started),
        (encode_thread, encode_started),
        (audio_thread, audio_started),
    ):
        if started:
            thread.join(timeout=1.0)
    workers_stopped = all(
        thread is None or not thread.is_alive()
        for thread in (capture_thread, encode_thread, audio_thread)
    )
    process_stopped = proc is None or proc.poll() is not None
    return (
        workers_stopped
        and process_stopped
        and not state._session_cleanup_incomplete
    )
def session():
    tmpdir = None
    proc = None
    capture_thread = None
    encode_thread = None
    audio_thread = None
    power_request_active = False
    session_failed = False
    try:
        try:
            _set_recording_power_state(True)
            power_request_active = True
        except Exception as e:
            print(f"Power protection request failed: {e}")
            traceback.print_exc()
            ui.ui_post(lambda: ui.set_status(
                "Power protection unavailable - recording continues",
                ui.AMBER,
            ))
        state.monitor = monitors.detect_monitor()
        state.capture_width  = state.monitor["width"]
        state.capture_height = state.monitor["height"]
        state.output_width, state.output_height = ui._resolve_output_resolution(
            state.quality_final,
            state.monitor
        )
        tmpdir     = tempfile.mkdtemp(prefix="screenrec_")
        temp_files._tempdirs.append(tmpdir)
        video_temp = os.path.join(tmpdir, "video" + state.format)
        audio_temp = os.path.join(tmpdir, "audio.wav")
        with state.audio_lock:
            state.mic_frames.clear()
            state.loop_frames.clear()
        while not state.Frames.empty():
            try:
                state.Frames.get_nowait()
            except queue.Empty:
                break
        state.dropped_frames = 0
        state.captured_frames = 0
        state.encoded_frames = 0
        state.capture_duration = 0.0
        state.capture_finished.clear()
        state.audio_failed.clear()
        try:
            ffmpeg_path = ffmpeg.find_ffmpeg()
        except FileNotFoundError as e:
            temp_files._remove_tempdir(tmpdir)
            ui.ui_post(lambda err=e: messagebox.showerror("FFmpeg missing", str(err)))
            return
        cmd = ffmpeg.build_record_cmd(ffmpeg_path, video_temp)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                bufsize=0,
                creationflags=subprocess.CREATE_NO_WINDOW
            )
        except OSError as e:
            temp_files._remove_tempdir(tmpdir)
            ui.ui_post(lambda err=e: messagebox.showerror(
                "FFmpeg failed to start", str(err)
            ))
            return
        capture_thread = threading.Thread(target=capture.capture, daemon=True)
        encode_thread  = threading.Thread(target=capture.encode, args=(proc,), daemon=True)
        audio_thread   = threading.Thread(target=audio.audio_worker, args=(audio_temp,), daemon=True)
        audio_thread.start()
        start_time = time.perf_counter()
        capture_thread.start()
        encode_thread.start()
        state.audio_started.wait(timeout=6.0)
        state.stop_event.wait()
        stop_time = time.perf_counter()
        if power_request_active:
            try:
                _set_recording_power_state(False)
                power_request_active = False
            except Exception as e:
                print(f"Power release after stop failed (retrying at cleanup): {e}")
                traceback.print_exc()
        elapsed = stop_time - start_time
        capture_thread.join(timeout=10.0)
        if capture_thread.is_alive():
            raise RuntimeError(
                "Screen capture thread did not stop within 10 seconds."
            )
        encode_thread.join(timeout=30.0)
        if encode_thread.is_alive():
            raise RuntimeError(
                "Video encoder thread did not finish within 30 seconds."
            )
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
        try:
            rc = proc.wait(timeout=30.0)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(
                "FFmpeg did not exit within 30 seconds."
            ) from e
        if (
            state.encoded_frames == 0
            and not state.capture_failed.is_set()
            and not state.encoder_failed.is_set()
        ):
            temp_files._remove_tempdir(tmpdir)
            if state.save_requested:
                ui.ui_post(lambda: messagebox.showwarning(
                    "Nothing to save",
                    "No video frames were captured. "
                    "Wait until screen capture has started before stopping.",
                    parent=ui.window
                ))
            else:
                ui.ui_post(lambda: ui.set_status("Discarded", "#aaaaaa"))
            return
        if (
            state.encoded_frames <= 0
            or not os.path.isfile(video_temp)
            or os.path.getsize(video_temp) == 0
        ):
            state.capture_failed.set()
        if rc != 0 or state.encoder_failed.is_set() or state.capture_failed.is_set():
            if state.discard_requested:
                temp_files._remove_tempdir(tmpdir)
                ui.ui_post(lambda: ui.set_status("Discarded", "#aaaaaa"))
                return
            if state.capture_failed.is_set():
                error = "Screen capture failed unexpectedly."
            elif state.encoder_failed.is_set():
                error = f"Video encoder failed. FFmpeg exited with code {rc}."
            else:
                error = f"FFmpeg exited with code {rc}"
            ui.ui_post(lambda: ui.set_status("Save failed", "#ff7777"))
            ask_keep_temp_files(tmpdir, error)
            return
        if not state.save_requested:
            if state.monitor_loss_save_cancelled.is_set():
                ask_keep_temp_files(
                    tmpdir,
                    "The monitor was disconnected and the Save As dialog was cancelled."
                )
            else:
                ui.ui_post(lambda: ui.set_status("Discarded", "#aaaaaa"))
                temp_files._remove_tempdir(tmpdir)
            return
        ui.ui_post(lambda: ui.set_status("Saving...", "#e5b567"))
        out_path = state.filename + state.format
        have_audio = os.path.exists(audio_temp) and os.path.getsize(audio_temp) > 44
        if have_audio:
            audio_sec = (os.path.getsize(audio_temp) - 44) / (state.SAMPLE_RATE * state.CHANNELS * 2)
        else:
            audio_sec = 0.0
        save_succeeded = False
        staging_path = None
        try:
            output_dir = os.path.dirname(os.path.abspath(out_path))
            fd, staging_path = tempfile.mkstemp(
                prefix="screenrec_",
                suffix=f".partial{state.format}",
                dir=output_dir,
            )
            os.close(fd)
            temp_files._partial_files.append(staging_path)
            compress_cmd = (
                ffmpeg.build_compress_cmd(
                    ffmpeg_path,
                    video_temp,
                    audio_temp,
                    staging_path,
                    have_audio
                )
                if state.compress_final else None
            )
            if compress_cmd:
                try:
                    in_mb = os.path.getsize(video_temp) / (1024 * 1024)
                except OSError:
                    in_mb = None
                ui.ui_post(lambda: (
                    ui.window.title("Screen Recorder — Compressing..."),
                    ui.set_status("Compressing...", "#5dade2")
                ))
                compression_timeout = max(
                    1800.0,
                    min(
                        (state.encoded_frames / state.fps_output) * 10.0,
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
                    else:
                        pass
                except OSError:
                    pass
            elif have_audio:
                if state.format == ".webm":
                    acodec = ["-c:a", "libopus", "-b:a", "128k"]
                elif state.format == ".wmv":
                    acodec = ["-c:a", "wmav2", "-b:a", "128k"]
                elif state.format == ".avi":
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
                merge_timeout = max(
                    600.0,
                    min(
                        (state.encoded_frames / state.fps_output) * 3.0,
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
            if (
                not os.path.isfile(staging_path)
                or os.path.getsize(staging_path) == 0
            ):
                raise RuntimeError(
                    "The output file was not created correctly."
                )
            os.replace(staging_path, out_path)
            if staging_path in temp_files._partial_files:
                temp_files._partial_files.remove(staging_path)
            staging_path = None
            save_succeeded = True
            if state.aec_failure is not None:
                # AEC could not run (see _write_mixed_audio_wav): keep the
                # recording, but surface the fallback in the status bar
                # instead of a plain "Saved".
                saved_text = "Saved - AEC failed, no echo cancellation"
            else:
                saved_text = "Saved"
            ui.ui_post(lambda: (
                ui.window.title("Screen Recorder"),
                ui.set_status(saved_text, "#70c78a")
            ))
        except Exception as e:
            if staging_path:
                try:
                    os.remove(staging_path)
                except FileNotFoundError:
                    pass
                except OSError as cleanup_error:
                    pass
                if not os.path.exists(staging_path):
                    if staging_path in temp_files._partial_files:
                        temp_files._partial_files.remove(staging_path)
            ui.ui_post(lambda: (
                ui.window.title("Screen Recorder"),
                ui.set_status("Save failed", "#ff7777")
            ))
            ui.ui_post(lambda err=e: messagebox.showerror(
                "Save failed",
                f"Could not write {out_path}:\n{err}"
            ))
        if save_succeeded:
            temp_files._remove_tempdir(tmpdir)
            if (
                state.audio_failed.is_set()
                or state.system_audio_interrupted.is_set()
                or state.mic_audio_interrupted.is_set()
                or state.system_audio_discontinuity.is_set()
            ):
                warning_parts = []
                if state.mic_audio_interrupted.is_set():
                    warning_parts.append(
                        "Microphone input was disconnected or temporarily interrupted. "
                        "The missing interval was preserved as silence. The recorder "
                        "only attempts to resume the same selected microphone and does "
                        "not automatically switch to another input."
                    )
                if state.system_audio_interrupted.is_set():
                    warning_parts.append(
                        "System audio was interrupted because its Windows playback "
                        "endpoint became unavailable.\n\n"
                        "The recorder checked for a new default playback device and "
                        "reconnected when one was available. Any system audio already "
                        "captured was preserved. There may be missing or silent audio "
                        "during or after the interruption."
                    )
                if state.audio_failed.is_set():
                    warning_parts.append(
                        "One or more selected audio sources failed or produced no audio."
                    )
                warning_parts.append(
                    "Your video was saved with the audio that was successfully captured."
                )
                warning_message = "\n\n".join(warning_parts)
                ui.ui_post(lambda msg=warning_message: messagebox.showwarning(
                    "Audio recording issue",
                    msg,
                    parent=ui.window
                ))
        else:
            ask_keep_temp_files(tmpdir, "The recording could not be saved.")
    except Exception as e:
        session_failed = True
        traceback.print_exc()
        ui.ui_post(lambda: ui.set_status("Save failed", "#ff7777"))
        try:
            cleanup_complete = _emergency_stop_session(
                proc,
                capture_thread,
                encode_thread,
                audio_thread
            )
        except Exception as cleanup_error:
            cleanup_complete = False
        if not cleanup_complete:
            state._session_cleanup_incomplete = True
            preserved_path = None
            if tmpdir and os.path.isdir(tmpdir):
                preserved_path = tmpdir
                if tmpdir in temp_files._tempdirs:
                    temp_files._tempdirs.remove(tmpdir)
            ui.ui_post(lambda err=e, path=preserved_path: messagebox.showerror(
                "Cleanup incomplete",
                f"An unexpected error occurred:\n{err}\n\n"
                "One or more recording workers or FFmpeg could not be stopped.\n"
                "Please restart the application before recording again."
                + (f"\n\nTemporary files preserved at:\n{path}" if path else ""),
                parent=ui.window
            ))
        elif tmpdir and tmpdir in temp_files._tempdirs:
            ask_keep_temp_files(
                tmpdir,
                f"An unexpected error occurred during recording:\n{e}"
            )
        else:
            ui.ui_post(lambda err=e: messagebox.showerror(
                "Unexpected Error",
                f"An unexpected error occurred:\n{err}"
            ))
    finally:
        if power_request_active:
            try:
                _set_recording_power_state(False)
            except Exception as e:
                print(f"Power state still held after recording: {e}")
                traceback.print_exc()
                if not session_failed:
                    ui.ui_post(lambda: ui.set_status(
                        "Power protection release failed", ui.AMBER
                    ))
        state.recording = False
        ui.ui_post(ui._ui_sync_after_session)