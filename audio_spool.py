"""Disk-backed chunk spool used by the audio recording threads."""
import os
import queue
import threading
import time

import numpy as np

import state


class AudioChunkSpool:
    def __init__(self, path, label, max_pending=512):
        self.path = path
        self.label = label
        self.chunks = []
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
        timestamp, data = item
        with self._state_lock:
            if self._closed or self._error is not None:
                return False
            try:
                data = np.asarray(data)
                if data.ndim == 1:
                    data = data.reshape(-1, 1)
                if data.shape[1] == 1:
                    data = np.repeat(data, state.CHANNELS, axis=1)
                elif data.shape[1] > state.CHANNELS:
                    data = data[:, :state.CHANNELS]
                data = np.ascontiguousarray(data, dtype="<i2")
                if not len(data):
                    return True
                self._queue.put_nowait((float(timestamp), data))
                return True
            except queue.Full:
                state.audio_failed.set()
                if not self._overflow_reported:
                    self._overflow_reported = True
                return False
            except Exception as e:
                state.audio_failed.set()
                return False
    def _writer(self):
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                timestamp, data = item
                offset_frames = (
                    self._file.tell() // (state.CHANNELS * 2)
                )
                self._file.write(data.tobytes(order="C"))
                self.chunks.append((
                    timestamp,
                    offset_frames,
                    len(data)
                ))
        except Exception as e:
            self._error = e
            state.audio_failed.set()
        finally:
            try:
                self._file.flush()
                self._file.close()
            except Exception as e:
                self._error = self._error or e
                state.audio_failed.set()
    def close(self, timeout=10.0):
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
            state.audio_failed.set()
            return False
        return self._error is None
    def cleanup(self):
        if not self.close():
            return False
        try:
            if os.path.isfile(self.path):
                os.remove(self.path)
            return True
        except OSError as e:
            return False