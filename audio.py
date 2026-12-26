"""Audio recording: microphone and system-audio capture, timing, and mixing.

Contains the audio timing helpers, device enumeration/reconnection logic,
the WAV writers, and the ``audio_worker`` / ``record_audio`` entry points
used by the session thread.
"""
import ctypes
import os
import tempfile
import threading
import time
import traceback
import wave

import numpy as np
import soundcard as sc
import sounddevice
import warnings

from pywebrtc_audio import AudioProcessor

import audio_spool
import state

_microphone_sample_rates = {}
def _active_time_from_perf(perf_time, epoch, pauses):
    paused_duration = 0.0
    for pause_start, pause_end in pauses:
        overlap_start = max(epoch, pause_start)
        overlap_end = min(perf_time, pause_end)
        if overlap_end > overlap_start:
            paused_duration += overlap_end - overlap_start
    return max(0.0, perf_time - epoch - paused_duration)
def _snapshot_pause_intervals():
    with state.pause_lock:
        pauses = list(state.pause_intervals)
        if state.pause_mark is not None:
            pause_end = time.perf_counter()
            if pause_end > state.pause_mark:
                pauses.append((state.pause_mark, pause_end))
    return sorted(pauses)
def _log_chunk_timing(label, chunks):
    if chunks is None:
        return
    is_spool = isinstance(chunks, audio_spool.AudioChunkSpool)
    if is_spool:
        ordered = sorted(chunks.chunks, key=lambda item: item[0])
    else:
        ordered = sorted(chunks, key=lambda item: item[0])
    if len(ordered) < 2:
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
            previous_start + previous_length / state.SAMPLE_RATE
        )
        gap_ms = (current_start - expected_next) * 1000
        gaps_ms.append(gap_ms)
    if not gaps_ms:
        return
    gaps_ms = np.asarray(gaps_ms)
    absolute_gaps = np.abs(gaps_ms)
def _assemble_timed_audio(chunks, epoch, pauses, storage_dir):
    empty = np.zeros((0, state.CHANNELS), dtype=np.int16)
    if epoch is None:
        return empty
    is_spool = isinstance(chunks, audio_spool.AudioChunkSpool)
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
            frame_bytes = state.CHANNELS * 2
            file_size = os.path.getsize(chunks.path)
            if file_size % frame_bytes != 0:
                raise RuntimeError(
                    f"{chunks.label} audio spool has an incomplete frame."
                )
            source_frame_count = file_size // frame_bytes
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
                shape=(source_frame_count, state.CHANNELS)
            )
        else:
            for chunk_start, chunk in source_chunks:
                data = np.asarray(chunk)
                if data.ndim == 1:
                    data = data.reshape(-1, 1)
                if data.shape[1] == 1:
                    data = np.repeat(data, state.CHANNELS, axis=1)
                elif data.shape[1] > state.CHANNELS:
                    data = data[:, :state.CHANNELS]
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
        groups = []
        group_start = normalized[0][0]
        group_chunks = [normalized[0]]
        previous_start = normalized[0][0]
        previous_length = normalized[0][3]
        gap_limit = 0.050
        for record in normalized[1:]:
            chunk_start = record[0]
            chunk_length = record[3]
            expected_next = (
                previous_start + previous_length / state.SAMPLE_RATE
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
                    (epoch - group_start) * state.SAMPLE_RATE
                ))
            )
            if first_index >= frame_count:
                continue
            cursor = first_index
            ranges = []
            for pause_start, pause_end in pauses:
                pause_first = max(
                    first_index,
                    int(np.ceil(
                        (pause_start - group_start) * state.SAMPLE_RATE
                    ))
                )
                pause_last = min(
                    frame_count,
                    int(np.ceil(
                        (pause_end - group_start) * state.SAMPLE_RATE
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
            for segment_start, segment_end in ranges:
                if segment_end <= segment_start:
                    continue
                segment_perf = (
                    group_start + segment_start / state.SAMPLE_RATE
                )
                active_start = _active_time_from_perf(
                    segment_perf,
                    epoch,
                    pauses
                )
                segment_output_start = int(round(
                    active_start * state.SAMPLE_RATE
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
                shape=(total_samples, state.CHANNELS)
            )
            # The backing file was just created, so unwritten regions
            # (e.g. around pauses) already read as zeros; the full
            # zero-fill pass is unnecessary.
            def read_chunk_slice(record, local_start, local_end):
                if is_spool:
                    file_offset = record[1]
                    return source_audio[
                        file_offset + local_start:
                        file_offset + local_end
                    ]
                data = record[2]
                return data[local_start:local_end]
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
    if not isinstance(audio, np.memmap):
        return
    backing_path = audio.filename
    mmap_handle = getattr(audio, "_mmap", None)
    try:
        audio.flush()
    except Exception as e:
        pass
    try:
        if mmap_handle is not None:
            mmap_handle.close()
    except Exception as e:
        pass
    if backing_path and os.path.isfile(backing_path):
        try:
            os.remove(backing_path)
        except OSError as e:
            pass
def _pad_audio_to_samples(audio, target_samples, storage_dir):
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
            shape=(target_samples, state.CHANNELS)
        )
        # Fresh file: unwritten padding region already reads as zeros.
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
def _audio_callback(indata, frame_count, time_info, status, target):
    if status:
        if getattr(status, "input_overflow", False):
            state.mic_audio_interrupted.set()
    if state.stop_event.is_set() or not state.capture_ready.is_set():
        return
    if state.mic_clock_offset is None:
        return
    callback_perf = time.perf_counter()
    try:
        adc_time = float(time_info.inputBufferAdcTime)
        if np.isfinite(adc_time) and adc_time > 0:
            chunk_start_perf = adc_time + state.mic_clock_offset
        else:
            current_time = float(time_info.currentTime)
            if np.isfinite(current_time) and current_time > 0:
                chunk_start_perf = (
                    current_time
                    + state.mic_clock_offset
                    - frame_count / state.SAMPLE_RATE
                )
            else:
                chunk_start_perf = (
                    callback_perf - frame_count / state.SAMPLE_RATE
                )
    except (AttributeError, TypeError, ValueError):
        chunk_start_perf = (
            callback_perf - frame_count / state.SAMPLE_RATE
        )
    if not np.isfinite(chunk_start_perf):
        state.audio_failed.set()
        return
    if state.pause_event.is_set():
        with state.pause_lock:
            current_pause_start = state.pause_mark
        if (
            current_pause_start is None
            or chunk_start_perf >= current_pause_start
        ):
            return
    audio_chunk = indata.copy()
    if audio_chunk.shape[1] == 1:
        audio_chunk = np.repeat(
            audio_chunk, state.CHANNELS, axis=1
        )
    with state.audio_lock:
        target.append((chunk_start_perf, audio_chunk))
def _scan_microphones():
    try:
        devices = list(sounddevice.query_devices())
        hostapis = list(sounddevice.query_hostapis())
    except Exception as e:
        return [], None
    try:
        global_default = sounddevice.default.device[0]
    except Exception:
        global_default = None
    api_order = []
    for i, api in enumerate(hostapis):
        if "WASAPI" in api["name"].upper():
            api_order.append(i)
    if (
        global_default is not None
        and 0 <= global_default < len(devices)
    ):
        default_api = devices[global_default]["hostapi"]
        if default_api not in api_order:
            api_order.append(default_api)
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
    if selected_key is None:
        return None
    exact_matches = [
        item for item in devices
        if item[2] == selected_key and item[0] is not None
    ]
    if len(exact_matches) == 1:
        return exact_matches[0]
    if exact_matches:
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
    state.microphone_devices, state.default_mic_idx = _scan_microphones()
    state.selected_mic_idx = state.default_mic_idx
    state.selected_mic_key = next(
        (
            key
            for device_idx, _label, key in state.microphone_devices
            if device_idx == state.selected_mic_idx
        ),
        None
    )
    for device_idx, _label, key in state.microphone_devices:
        try:
            info = sounddevice.query_devices(device_idx)
            rate = int(round(float(info["default_samplerate"])))
            if rate > 0:
                _microphone_sample_rates.setdefault(key, rate)
        except Exception:
            pass
def _get_native_microphone_signature():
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
        return default_id, microphone_ids
    except Exception as e:
        now = time.monotonic()
        if now - state._last_microphone_enumeration_error >= 5.0:
            state._last_microphone_enumeration_error = now
        return None
def _refresh_portaudio_device_list(allow_active_recording=False):
    if not allow_active_recording and (
        state.recording
        or state.recording_finishing
        or (
            state.session_thread is not None
            and state.session_thread.is_alive()
        )
    ):
        return False
    initialized_count = getattr(sounddevice, "_initialized", None)
    if initialized_count is None:
        return False
    target_count = max(1, int(initialized_count))
    try:
        for _ in range(int(initialized_count)):
            sounddevice._terminate()
        for _ in range(target_count):
            sounddevice._initialize()
        return True
    except Exception as e:
        try:
            current_count = int(
                getattr(sounddevice, "_initialized", 0)
            )
            while current_count < target_count:
                sounddevice._initialize()
                current_count = int(sounddevice._initialized)
        except Exception as recovery_error:
            pass
        return False
def _is_wasapi_device_invalidated(error):
    message = str(error).lower()
    return (
        "0x88890004" in message
        or (
            isinstance(error, IndexError)
            and "no device with id" in message
        )
    )
def _find_replacement_default_speaker(previous_speaker_id):
    deadline = (
        time.monotonic() + state.SYSTEM_AUDIO_RECONNECT_TIMEOUT
    )
    enumeration_error_reported = False
    same_id_candidate_since = None
    while not state.stop_event.is_set():
        try:
            available_speakers = sc.all_speakers()
            default_speaker = sc.default_speaker()
            default_id = getattr(default_speaker, "id", None)
            speakers_by_id = {
                speaker.id: speaker
                for speaker in available_speakers
            }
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
            same_id_candidate_since = None
            if not enumeration_error_reported:
                enumeration_error_reported = True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        state.stop_event.wait(
            min(state.SYSTEM_AUDIO_RECONNECT_INTERVAL, remaining)
        )
    return None
def _release_wasapi_recorder_handles(recorder):
    try:
        from soundcard import mediafoundation as sc_mediafoundation
    except Exception as e:
        state._session_cleanup_incomplete = True
        return False
    cleanup_ok = True
    for attribute in ("_ppCaptureClient", "_ptr"):
        pointer = getattr(recorder, attribute, None)
        if pointer is None:
            continue
        try:
            sc_mediafoundation._com.release(pointer)
            setattr(recorder, attribute, None)
        except Exception as e:
            cleanup_ok = False
    if not cleanup_ok:
        state._session_cleanup_incomplete = True
    return cleanup_ok
def _capture_system_audio_from_speaker(speaker, spool):
    loopback_mic = sc.get_microphone(
        id=speaker.id,
        include_loopback=True
    )
    if loopback_mic is None:
        raise RuntimeError(
            f"Could not find loopback for {speaker.name}."
        )
    recorder = loopback_mic.recorder(
    samplerate=state.SAMPLE_RATE,
    channels=state.CHANNELS,
    blocksize=4096
    )
    entered = False
    primary_error = None
    primary_traceback = None
    try:
        recorder.__enter__()
        entered = True
        state.system_ready.set()
        while not state.capture_ready.is_set() and not state.stop_event.is_set():
            recorder.record(numframes=1024)
        next_chunk_start_perf = None
        while not state.stop_event.is_set():
            with warnings.catch_warnings(record=True) as caught:
                data = recorder.record(numframes=1024)
            read_end = time.perf_counter()
            discontinuity = False
            for item in caught:
                warning_text = str(item.message)
                if "data discontinuity in recording" in warning_text.lower():
                    discontinuity = True
                else:
                    pass
            if discontinuity:
                state.system_audio_discontinuity.set()
            if data is None or len(data) == 0:
                continue
            if next_chunk_start_perf is None:
                chunk_start_perf = (
                    read_end - len(data) / state.SAMPLE_RATE
                )
            else:
                chunk_start_perf = next_chunk_start_perf
            next_chunk_start_perf = (
                chunk_start_perf + len(data) / state.SAMPLE_RATE
            )
            if state.pause_event.is_set():
                with state.pause_lock:
                    current_pause_start = state.pause_mark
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
                if not state.stop_event.is_set():
                    state.audio_failed.set()
    except Exception as e:
        primary_error = e
        primary_traceback = e.__traceback__
    finally:
        if entered:
            try:
                recorder.__exit__(None, None, None)
            except Exception as cleanup_error:
                if primary_error is None:
                    primary_error = cleanup_error
                    primary_traceback = cleanup_error.__traceback__
                _release_wasapi_recorder_handles(recorder)
        else:
            _release_wasapi_recorder_handles(recorder)
    if primary_error is not None:
        raise primary_error.with_traceback(primary_traceback)
def _record_system_audio_thread(spool):
    com_initialized = False
    try:
        result = ctypes.windll.ole32.CoInitialize(None)
        com_initialized = result in (0, 1)
        speaker = sc.default_speaker()
        if speaker is None or getattr(speaker, "id", None) is None:
            raise RuntimeError(
                "Windows has no usable default playback device."
            )
        while not state.stop_event.is_set():
            try:
                _capture_system_audio_from_speaker(speaker, spool)
                return
            except Exception as e:
                if not _is_wasapi_device_invalidated(e):
                    raise
                state.system_audio_interrupted.set()
                replacement = _find_replacement_default_speaker(
                    speaker.id
                )
                if replacement is None:
                    return
                speaker = replacement
    except Exception as e:
        traceback.print_exc()
        state.audio_failed.set()
    finally:
        state.system_ready.set()
        if com_initialized:
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception as e:
                pass
def _write_mixed_audio_wav(path, mic, loop, use_aec=False):
    temporary_path = path + ".partial"
    total_samples = max(len(mic), len(loop))
    chunk_frames = state.SAMPLE_RATE * 10
    aec = None
    aec_failure = None
    if use_aec:
        try:
            aec = AudioProcessor(
                sample_rate=state.SAMPLE_RATE,
                num_channels=state.CHANNELS,
                echo_cancellation=True,
                noise_suppression=False,
                auto_gain_control=False,
                stream_delay_ms=0,
            )
        except Exception as e:
            aec_failure = e
    def write_chunks(processor):
        aec_error = None
        with wave.open(temporary_path, "wb") as wav_file:
            wav_file.setnchannels(state.CHANNELS)
            wav_file.setsampwidth(2)
            wav_file.setframerate(state.SAMPLE_RATE)
            for start in range(0, total_samples, chunk_frames):
                end = min(start + chunk_frames, total_samples)
                frame_count = end - start
                mic_chunk = np.zeros(
                    (frame_count, state.CHANNELS),
                    dtype=np.int16
                )
                loop_chunk = np.zeros_like(mic_chunk)
                mic_end = min(end, len(mic))
                if start < mic_end:
                    mic_chunk[:mic_end - start] = mic[start:mic_end]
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
                            .reshape(frame_count, state.CHANNELS)
                            .astype(np.int16, copy=False)
                        )
                    except Exception as e:
                        aec_error = e
                        break
                else:
                    mic_for_mix = mic_chunk
                mixed_chunk = mic_for_mix.astype(np.int32)
                mixed_chunk += (loop_chunk * 0.7).astype(np.int32)
                np.clip(
                    mixed_chunk,
                    -32768,
                    32767,
                    out=mixed_chunk
                )
                wav_file.writeframesraw(
                    mixed_chunk.astype("<i2", copy=False).tobytes()
                )
        return aec_error
    if aec is not None:
        aec_error = write_chunks(aec)
        if aec_error is not None:
            aec_failure = aec_error
            write_chunks(None)
    else:
        write_chunks(None)
    if aec_failure is not None:
        # Make the fallback visible instead of silent: log it and record
        # it on state so the final "Saved" status can tell the user that
        # echo cancellation did not run (session.py reads aec_failure).
        traceback.print_exception(aec_failure)
        state.aec_failure = aec_failure
    os.replace(temporary_path, path)
    return total_samples
def _write_single_source_audio_wav(path, audio):
    temporary_path = path + ".partial"
    chunk_frames = state.SAMPLE_RATE * 10
    with wave.open(temporary_path, "wb") as wav_file:
        wav_file.setnchannels(state.CHANNELS)
        wav_file.setsampwidth(2)
        wav_file.setframerate(state.SAMPLE_RATE)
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
    # Deferred: a module-level `import ui` would make audio <-> ui
    # circular, and ui is only needed inside this posted callback.
    import ui
    def update_status():
        if not state.recording or state.recording_finishing:
            return
        if restore:
            if state.pause_event.is_set():
                ui.set_status("Paused", ui.AMBER)
            else:
                ui.set_status("Recording", ui.ACCENT)
        else:
            ui.set_status(message, color)
    ui.ui_post(update_status)
def _open_microphone_stream(
    device_idx,
    spool,
    finished_event,
    device_key=None,
    required_rate=None,
):
    device_info = sounddevice.query_devices(device_idx)
    mic_channels = min(
        state.CHANNELS,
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
            state.DEFAULT_SAMPLE_RATE,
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
                dtype=state.DTYPE,
                samplerate=rate,
            )
            selected_rate = rate
            break
        except Exception as e:
            reason = " ".join(str(e).split())
            rejected_rates.append(f"{rate} Hz: {reason[:160]}")
            continue
    if selected_rate is None:
        details = ""
        if rejected_rates:
            details = " Reasons: " + "; ".join(rejected_rates)
        raise RuntimeError(
            "The selected microphone does not support the required "
            f"sample rate: {candidate_rates}{details}"
        )
    state.SAMPLE_RATE = selected_rate
    state.mic_clock_offset = None
    finished_event.clear()
    stream = sounddevice.InputStream(
        samplerate=state.SAMPLE_RATE,
        channels=mic_channels,
        dtype=state.DTYPE,
        device=device_idx,
        callback=lambda *a, target=spool: _audio_callback(
            *a, target=target
        ),
        finished_callback=finished_event.set,
    )
    try:
        actual_rate = float(stream.samplerate)
        if abs(actual_rate - state.SAMPLE_RATE) > 0.5:
            raise RuntimeError(
                f"PortAudio opened the microphone at {actual_rate:g} Hz, "
                f"but the recording session expects {state.SAMPLE_RATE} Hz."
            )
        stream.start()
        before = time.perf_counter()
        stream_time = stream.time
        after = time.perf_counter()
        state.mic_clock_offset = (
            (before + after) / 2.0
        ) - stream_time
    except Exception:
        state.mic_clock_offset = None
        try:
            stream.close()
        except Exception:
            pass
        raise
    if device_key is not None:
        _microphone_sample_rates[device_key] = state.SAMPLE_RATE
    return stream
def _close_microphone_stream(stream):
    state.mic_clock_offset = None
    if stream is None:
        return True
    try:
        if stream.active:
            stream.stop()
    except Exception as e:
        pass
    try:
        stream.close()
        return True
    except Exception as e:
        return False
def record_audio(path):
    mic_device_key = state.selected_mic_key
    if mic_device_key is None and state.selected_mic_idx is not None:
        mic_device_key = next(
            (
                key
                for device_idx, _label, key in state.microphone_devices
                if device_idx == state.selected_mic_idx
            ),
            None
        )
    state.SAMPLE_RATE = (
        _microphone_sample_rates.get(mic_device_key, state.DEFAULT_SAMPLE_RATE)
        if state.audio_mode in ("mic", "mic+system") and mic_device_key is not None
        else state.DEFAULT_SAMPLE_RATE
    )
    initial_mic_entry = next(
        (
            item for item in state.microphone_devices
            if item[0] == state.selected_mic_idx
            and item[2] == mic_device_key
            and item[0] is not None
        ),
        None
    )
    if initial_mic_entry is None:
        initial_mic_entry = _find_microphone_by_key(
            state.microphone_devices,
            mic_device_key
        )
    mic_initial_index = (
        initial_mic_entry[0]
        if initial_mic_entry is not None
        else None
    )
    if initial_mic_entry is not None:
        mic_device_key = initial_mic_entry[2]
        state.selected_mic_key = mic_device_key
    if (
        mic_device_key is not None
        and state.audio_mode in ("mic", "mic+system")
    ):
        current_native_signature = _get_native_microphone_signature()
        if (
            mic_initial_index is None
            or state.microphone_inventory_dirty.is_set()
            or (
                current_native_signature is not None
                and current_native_signature != state._native_microphone_signature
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
                    state.selected_mic_key = mic_device_key
                state.selected_mic_idx = mic_initial_index
                refreshed_signature = _get_native_microphone_signature()
                if refreshed_signature is not None:
                    state._native_microphone_signature = refreshed_signature
                state.microphone_inventory_dirty.set()
            else:
                mic_initial_index = None
                state.selected_mic_idx = None
    state.mic_clock_offset = None
    state._active_mic_spool = None
    state._active_loop_spool = None
    mic_spool = None
    loop_spool = None
    mic_stream = None
    mic_finished = threading.Event()
    mic_retry_index = None
    mic_next_retry_at = 0.0
    mic_inventory_retry_at = None
    system_thread = None
    if state.audio_mode in ("mic", "mic+system"):
        try:
            mic_spool = audio_spool.AudioChunkSpool(
                os.path.join(
                    os.path.dirname(os.path.abspath(path)),
                    "microphone.raw"
                ),
                "Microphone"
            )
            state._active_mic_spool = mic_spool
            if mic_device_key is None:
                _post_microphone_status("No microphone selected")
            else:
                mic_retry_index = mic_initial_index
                if mic_retry_index is None:
                    _post_microphone_status("Microphone disconnected — waiting")
                    state.mic_audio_interrupted.set()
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
                        _post_microphone_status("Reconnecting microphone...")
                        state.mic_audio_interrupted.set()
                        mic_next_retry_at = (
                            time.monotonic()
                            + state.MICROPHONE_RECONNECT_RETRY_SECONDS
                        )
        except Exception as e:
            state.audio_failed.set()
    if state.audio_mode in ("system", "mic+system"):
        try:
            loop_spool = audio_spool.AudioChunkSpool(
                os.path.join(
                    os.path.dirname(os.path.abspath(path)),
                    "system.raw"
                ),
                "System audio"
            )
            state._active_loop_spool = loop_spool
            system_thread = threading.Thread(
                target=_record_system_audio_thread,
                args=(loop_spool,),
                daemon=True
            )
            system_thread.start()
        except Exception as e:
            state.audio_failed.set()
            system_thread = None
    if mic_spool is None and system_thread is None:
        state.audio_failed.set()
        state.audio_started.set()
        return
    if system_thread is not None:
        if not state.system_ready.wait(timeout=5.0):
            state.audio_failed.set()
    state.audio_started.set()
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
        close_ok = _close_microphone_stream(mic_stream)
        mic_stream = None
        if not close_ok:
            state._session_cleanup_incomplete = True
        return close_ok
    def refresh_and_reopen_selected_mic():
        nonlocal mic_stream, mic_retry_index, mic_next_retry_at
        nonlocal mic_inventory_retry_at, last_native_signature
        nonlocal mic_device_key
        if not close_current_mic():
            return
        if mic_device_key is None or state.stop_event.is_set():
            return
        if not _refresh_portaudio_device_list(allow_active_recording=True):
            mic_retry_index = None
            mic_inventory_retry_at = (
                time.monotonic()
                + state.MICROPHONE_RECONNECT_RETRY_SECONDS
            )
            _post_microphone_status("Reconnecting microphone...")
            return
        last_native_signature = _get_native_microphone_signature()
        state.microphone_inventory_dirty.set()
        available_devices, _new_default = _scan_microphones()
        selected_entry = _find_microphone_by_key(
            available_devices,
            mic_device_key
        )
        if selected_entry is None:
            mic_retry_index = None
            mic_inventory_retry_at = None
            _post_microphone_status("Microphone disconnected — waiting")
            return
        mic_retry_index = selected_entry[0]
        mic_inventory_retry_at = None
        mic_device_key = selected_entry[2]
        state.selected_mic_key = mic_device_key
        state.selected_mic_idx = mic_retry_index
        try:
            mic_stream = _open_microphone_stream(
                mic_retry_index,
                mic_spool,
                mic_finished,
                device_key=mic_device_key,
                required_rate=state.SAMPLE_RATE,
            )
            mic_inventory_retry_at = None
            _post_microphone_status(restore=True)
            mic_retry_index = None
        except Exception as e:
            mic_stream = None
            mic_next_retry_at = (
                time.monotonic()
                + state.MICROPHONE_RECONNECT_RETRY_SECONDS
            )
            _post_microphone_status("Reconnecting microphone...")
    if mic_spool is not None and mic_device_key is not None and mic_stream is None:
        refresh_and_reopen_selected_mic()
    try:
        while not state.stop_event.wait(state.MICROPHONE_RECONNECT_CHECK_INTERVAL):
            if mic_spool is None or mic_device_key is None:
                continue
            now = time.monotonic()
            current_signature = None
            stable_endpoint_change = False
            if (
                now - last_native_signature_check
                >= state.MICROPHONE_DEVICE_ENUMERATION_INTERVAL
            ):
                last_native_signature_check = now
                current_signature = _get_native_microphone_signature()
            if current_signature is not None:
                if current_signature != last_native_signature:
                    if current_signature != pending_signature:
                        pending_signature = current_signature
                        pending_signature_since = now
                    elif (
                        now - pending_signature_since
                        >= state.MICROPHONE_RECONNECT_STABLE_SECONDS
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
                state.mic_audio_interrupted.set()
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
                try:
                    mic_stream = _open_microphone_stream(
                        mic_retry_index,
                        mic_spool,
                        mic_finished,
                        device_key=mic_device_key,
                        required_rate=state.SAMPLE_RATE,
                    )
                    mic_inventory_retry_at = None
                    mic_retry_index = None
                except Exception as e:
                    mic_next_retry_at = (
                        now + state.MICROPHONE_RECONNECT_RETRY_SECONDS
                    )
                    _post_microphone_status("Reconnecting microphone...")
    finally:
        close_current_mic()
        if system_thread is not None:
            system_thread.join(timeout=5.0)
            if system_thread.is_alive():
                state.audio_failed.set()
                state._session_cleanup_incomplete = True
    if mic_spool is not None and not state.capture_finished.wait(timeout=10.0):
        state.audio_failed.set()
    if loop_spool is not None:
        spool_closed = loop_spool.close()
        if not spool_closed:
            state.audio_failed.set()
            if loop_spool._thread.is_alive():
                state._session_cleanup_incomplete = True
    if mic_spool is not None:
        spool_closed = mic_spool.close()
        if not spool_closed:
            state.audio_failed.set()
            if mic_spool._thread.is_alive():
                state._session_cleanup_incomplete = True
    with state.audio_lock:
        if mic_spool is not None and not mic_spool._thread.is_alive():
            mic_chunks = mic_spool
        else:
            mic_chunks = []
        if loop_spool is not None and not loop_spool._thread.is_alive():
            loop_chunks = loop_spool
        else:
            loop_chunks = list(state.loop_frames)
        state.mic_frames.clear()
        state.loop_frames.clear()
    _log_chunk_timing("Microphone", mic_chunks)
    _log_chunk_timing("System audio", loop_chunks)
    pauses = _snapshot_pause_intervals()
    audio_storage_dir = os.path.dirname(os.path.abspath(path))
    mic = _assemble_timed_audio(
        mic_chunks,
        state.recording_epoch,
        pauses,
        audio_storage_dir
    )
    mic_had_samples = len(mic) > 0
    if (
        mic_spool is not None
        and state.capture_finished.is_set()
        and state.captured_frames > 0
    ):
        target_video_frames = max(
            1,
            int(np.ceil(state.capture_duration * state.fps_output - 1e-9))
        )
        target_video_duration = target_video_frames / state.fps_output
        target_mic_samples = int(round(
            target_video_duration * state.SAMPLE_RATE
        ))
        mic = _pad_audio_to_samples(
            mic,
            target_mic_samples,
            audio_storage_dir
        )
    del mic_chunks
    loop = _assemble_timed_audio(
        loop_chunks,
        state.recording_epoch,
        pauses,
        audio_storage_dir
    )
    del loop_chunks
    if state.audio_mode in ("mic", "mic+system") and not mic_had_samples:
        state.audio_failed.set()
    if state.audio_mode in ("system", "mic+system") and len(loop) == 0:
        if state.system_audio_interrupted.is_set():
            pass
        else:
            state.audio_failed.set()
    audio = None
    saved_samples = 0
    try:
        if mic_had_samples and len(loop):
            saved_samples = _write_mixed_audio_wav(
                path,
                mic,
                loop,
                use_aec=state.aec_final
            )
        elif mic_had_samples:
            audio = mic
        elif len(loop):
            audio = loop
        elif mic_spool is not None and len(mic):
            audio = mic
        if audio is not None and len(audio):
            saved_samples = _write_single_source_audio_wav(path, audio)
        if saved_samples == 0:
            expected_system_only_interruption = (
                state.audio_mode == "system"
                and state.system_audio_interrupted.is_set()
            )
            if not expected_system_only_interruption:
                state.audio_failed.set()
            return
    finally:
        _release_aligned_audio(mic)
        _release_aligned_audio(loop)
def audio_worker(path):
    com_initialized = False
    try:
        if os.name == "nt":
            ole32 = ctypes.windll.ole32
            ole32.CoInitializeEx.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint
            ]
            ole32.CoInitializeEx.restype = ctypes.c_long
            hr = ole32.CoInitializeEx(None, 0)
            if hr in (0, 1):
                com_initialized = True
            elif hr == -2147417850:
                pass
            else:
                raise RuntimeError(
                    "Could not initialize COM on audio worker: "
                    f"HRESULT 0x{hr & 0xFFFFFFFF:08X}"
                )
        record_audio(path)
    except Exception as e:
        state.audio_failed.set()
        state.audio_started.set()
        traceback.print_exc()
    finally:
        spools = (
            state._active_mic_spool,
            state._active_loop_spool
        )
        state._active_mic_spool = None
        state._active_loop_spool = None
        for spool in spools:
            if spool is None:
                continue
            if spool._thread.is_alive():
                spool.close(timeout=5.0)
            if spool._thread.is_alive():
                state._session_cleanup_incomplete = True
            else:
                spool.cleanup()
        if com_initialized:
            try:
                ole32.CoUninitialize()
            except Exception as e:
                pass