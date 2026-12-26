"""Monitor enumeration and detection (Windows multi-monitor helpers)."""
import threading

import mss


_enum_lock = threading.Lock()
_enum_sct = None
def _get_enum_sct():
    """Shared MSS instance for monitor enumeration.

    Creating an MSS instance allocates a window handle; enumeration is
    polled every 0.5-1 s by the capture, preview, and UI threads, so one
    shared instance avoids repeated handle creation. The instance is only
    used for its ``_impl`` enumeration method (never the cached
    ``.monitors`` property), so it never serves a stale display snapshot.
    """
    global _enum_sct
    if _enum_sct is None:
        with _enum_lock:
            if _enum_sct is None:
                _enum_sct = mss.MSS()
    return _enum_sct
def _list_monitors():
    sct = _get_enum_sct()
    # Deliberately bypass the base-class cache: ``sct.monitors`` computes
    # the list once per instance and freezes it, so a shared instance
    # would miss monitor hot-plug/replug/resolution changes made after
    # startup. ``_impl.monitors()`` re-enumerates through
    # EnumDisplayMonitors on every call (~0.2 ms, thread-safe), which
    # keeps the shared instance correct.
    return [(i, m) for i, m in enumerate(sct._impl.monitors()) if i > 0]
def _monitor_signature(entries):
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
def detect_monitor():
    # Deferred imports: ui and preview are only needed here, and keeping
    # them out of the module level makes monitors.py a leaf module
    # instead of part of a monitors -> preview -> ui -> monitors cycle.
    import preview
    import ui
    monitor_list = _get_enum_sct()._impl.monitors()
    if not monitor_list:
        raise RuntimeError(
            "No monitors were detected. Connect a display and try again."
        )
    idx = preview.selected_monitor_idx
    if not (1 <= idx < len(monitor_list)):
        idx = 1
        preview.selected_monitor_idx = idx
        ui.ui_post(ui._handle_topology_change)
    mon = monitor_list[idx]
    return dict(mon)