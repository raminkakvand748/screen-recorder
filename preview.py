"""Live screen preview: preview thread, toggle button logic, dxcam helpers."""
import threading
import time
import tkinter

import mss
import numpy as np

import monitors
import state


preview_enabled     = threading.Event()
preview_thread      = None
preview_frame       = None
preview_frame_lock  = threading.Lock()
preview_cameras      = {}
preview_camera_lock  = threading.Lock()
selected_monitor_idx = 1
PREVIEW_W, PREVIEW_H = 700, 340
WINDOW_W             = 930
WINDOW_H_BASE        = 440
WINDOW_H_PREVIEW     = WINDOW_H_BASE + PREVIEW_H + 20
def preview_loop():
    global preview_frame, selected_monitor_idx
    # Deferred: cv2 is only needed once the preview actually runs, and a
    # module-level ui import would make preview <-> ui circular.
    import cv2
    import ui
    sct = None
    last_monitor_check = 0.0
    last_monitor_signature = None
    active_monitor_idx = None
    try:
        sct = mss.MSS()
        while preview_enabled.is_set():
            now = time.monotonic()
            if now - last_monitor_check >= 0.5:
                try:
                    monitor_entries = monitors._list_monitors()
                except Exception:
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
                if not connected_indices:
                    with preview_frame_lock:
                        preview_frame = None
                    last_monitor_check = now
                    time.sleep(0.1)
                    continue
                if selected_monitor_idx not in connected_indices:
                    old_index = selected_monitor_idx
                    selected_monitor_idx = connected_indices[0]
                    active_monitor_idx = None
                    with preview_frame_lock:
                        preview_frame = None
                    ui.ui_post(ui._handle_topology_change)
                elif topology_changed:
                    ui.ui_post(ui._handle_topology_change)
                last_monitor_check = now
            if not (1 <= selected_monitor_idx < len(sct.monitors)):
                last_monitor_check = 0.0
                time.sleep(0.05)
                continue
            current_monitor_idx = selected_monitor_idx
            monitor_info = sct.monitors[current_monitor_idx]
            try:
                screenshot = sct.grab(monitor_info)
            except Exception:
                last_monitor_check = 0.0
                time.sleep(0.1)
                continue
            if screenshot is None:
                time.sleep(0.1)
                continue
            if not preview_enabled.is_set():
                break
            if current_monitor_idx != selected_monitor_idx:
                continue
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
                active_monitor_idx = current_monitor_idx
            time.sleep(1.0 / 30.0)
    except Exception:
        preview_enabled.clear()
        ui.ui_post(lambda: (
            ui.preview_container.pack_forget(),
            ui.window.geometry(f"{WINDOW_W}x{WINDOW_H_BASE}")
        ))
    finally:
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass
def toggle_preview():
    global preview_thread, preview_frame
    # Deferred: see preview_loop.
    import ui
    if state.recording or state.recording_finishing:
        return
    if preview_enabled.is_set():
        preview_enabled.clear()
        if preview_thread is not None and preview_thread.is_alive():
            preview_thread.join(timeout=10.0)
        with preview_frame_lock:
            preview_frame = None
        ui.preview_container.pack_forget()
        ui.window.geometry(f"{WINDOW_W}x{WINDOW_H_BASE}")
        return
    if preview_thread is not None and preview_thread.is_alive():
        return
    ui.preview_container.pack(side=tkinter.TOP, padx=22, pady=(0, 14))
    ui.window.geometry(f"{WINDOW_W}x{WINDOW_H_PREVIEW}")
    preview_enabled.set()
    preview_thread = threading.Thread(target=preview_loop, daemon=True)
    preview_thread.start()
def _get_dxcam_target_for_monitor(monitor_info):
    # Deferred: dxcam costs ~230 ms to import and is not needed at startup.
    import dxcam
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
                desc = output.desc
                rect = desc.DesktopCoordinates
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
    global preview_cameras
    import dxcam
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
            except Exception:
                return None
        return preview_cameras[camera_key]
def _refresh_dxcam_inventory():
    import dxcam
    if state.recording or state.recording_finishing:
        return False
    if state._session_cleanup_incomplete:
        return False
    with preview_camera_lock:
        old_cameras = list(preview_cameras.values())
        for camera in old_cameras:
            try:
                if not camera.is_released:
                    camera.release()
            except Exception:
                state._session_cleanup_incomplete = True
                return False
        preview_cameras.clear()
        try:
            dxcam.__factory.__init__()
            output_details = dxcam.output_info()
        except Exception:
            return False
    return True