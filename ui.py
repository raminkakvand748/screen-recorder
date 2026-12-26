"""Tkinter user interface: window, widgets, callbacks, and startup."""
import ctypes
import os
import queue
import re
import threading
import time
import traceback
import tkinter
from tkinter import messagebox, filedialog

from PIL import Image, ImageTk

import audio
import ffmpeg
import monitors
import preview
import state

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
window.geometry(f"{preview.WINDOW_W}x{preview.WINDOW_H_BASE}")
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
        for attribute in (20, 19):
            result = set_attribute(
                hwnd,
                attribute,
                ctypes.byref(enabled),
                ctypes.sizeof(enabled),
            )
            if result == 0:
                break
    except Exception:
        pass
_apply_windows_dark_titlebar()
_ui_queue = queue.Queue()
def ui_post(fn):
    _ui_queue.put(fn)
def set_status(text, color=MUTED):
    status_label.config(text=text, fg=color)
def _pump_ui_queue():
    while True:
        try:
            fn = _ui_queue.get_nowait()
        except queue.Empty:
            break
        try:
            fn()
        except Exception:
            pass
    try:
        window.after(50, _pump_ui_queue)
    except tkinter.TclError:
        pass
def _thread_crash(args):
    try:
        ui_post(lambda: messagebox.showerror(
            "Background thread crashed",
            f"{args.thread.name} crashed:\n{args.exc_value}"))
    except Exception:
        pass
threading.excepthook = _thread_crash
def make_dropdown(parent, var, options, command, width=8):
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
    if state.recording or state.recording_finishing:
        return
    if (
        not preview.preview_enabled.is_set()
        and preview.preview_thread is not None
        and preview.preview_thread.is_alive()
    ):
        messagebox.showwarning(
            "Preview busy",
            "The preview is still shutting down. "
            "Please wait until it finishes, then start recording."
        )
        return
    if state._session_cleanup_incomplete:
        messagebox.showerror(
            "Restart required",
            "A previous recording could not be shut down completely.\n\n"
            "Please restart Screen Recorder before starting another recording."
        )
        return
    if not state.format:
        messagebox.showwarning("Format not set", "Pick a format from the dropdown.")
        return
    name = entry.get().strip()
    if not name:
        messagebox.showwarning("Missing filename", "Please enter a filename.")
        return
    try:
        ffmpeg.find_ffmpeg()
    except FileNotFoundError as e:
        messagebox.showerror("ffmpeg missing", str(e))
        return
    state.filename = re.sub(r'[<>:"/\\|?*]', "_", name)
    state.save_requested = False
    state.discard_requested = False
    state.stop_event.clear()
    state.pause_event.clear()
    state.audio_started.clear()
    state.capture_ready.clear()
    state.capture_paused.clear()
    state.capture_initialized.clear()
    state.system_ready.clear()
    state.system_audio_interrupted.clear()
    state.mic_audio_interrupted.clear()
    state.encoder_failed.clear()
    state.capture_failed.clear()
    state.monitor_lost_event.clear()
    state.monitor_loss_save_cancelled.clear()
    state.system_audio_discontinuity.clear()
    state.aec_failure = None
    with state.pause_lock:
        state.pause_accum = 0.0
        state.pause_mark = None
        state.pause_intervals.clear()
    state.recording_epoch = None
    state.mic_clock_offset = None
    state.preview_was_on = preview.preview_enabled.is_set()
    if state.preview_was_on:
        preview.toggle_preview()
        if preview.preview_thread is not None and preview.preview_thread.is_alive():
            messagebox.showerror(
                "Preview still running",
                "The preview could not stop properly. Please try again."
            )
            return
    pause_btn.config(state="normal", text="⏸",font=("Arial", 14), fg=ACCENT,
                   bg=BUTTON_BG, activebackground=PANEL_ALT, activeforeground=FG,
                   relief="flat")
    state.compress_final = compress_var.get()
    state.aec_final = aec_var.get()
    state.quality_final = quality_var.get()
    state._ui_sync_done = False
    state._close_when_session_done = False
    _set_recording_options_enabled(False)
    state.recording = True
    set_status("Recording", ACCENT)
    # Deferred: a module-level `import session` would make ui <-> session
    # circular, and session is only needed right here.
    import session
    state.session_thread = threading.Thread(target=session.session, daemon=True)
    state.session_thread.start()
def _handle_monitor_disconnect():
    if not state.monitor_lost_event.is_set():
        return
    if not state.recording or state.recording_finishing:
        return
    messagebox.showwarning(
        "Monitor disconnected",
        "The monitor being recorded was disconnected.\n\n"
        "Recording will stop. You can now save the video.",
        parent=window
    )
    stop_recording(auto_save=True)
def stop_recording(close_when_done=False, auto_save=False):
    if not state.recording or state.recording_finishing:
        return False
    was_already_paused = state.pause_event.is_set()
    if not was_already_paused:
        toggle_pause()
    if (
        state.capture_initialized.is_set()
        and not state.capture_paused.wait(timeout=2.0)
    ):
        if not was_already_paused:
            toggle_pause()
        return False
    no_video_frame_yet = (
        not state.capture_ready.is_set()
        and not state.capture_failed.is_set()
    )
    if no_video_frame_yet:
        if auto_save or close_when_done:
            choice = False
            if auto_save:
                messagebox.showwarning(
                    "Nothing to save",
                    "The monitor disconnected before the first video "
                    "frame was captured. There is no recording to save.",
                    parent=window
                )
        else:
            if state.pause_event.is_set():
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
    if choice is None:
        if not was_already_paused:
            toggle_pause()
        return False
    if choice:
        save_path = filedialog.asksaveasfilename(
            parent=window,
            title="Save recording",
            initialfile=entry.get().strip() or "recording",
            defaultextension=state.format,
            filetypes=[
                (f"{state.format[1:].upper()} video", f"*{state.format}"),
                ("All files", "*.*"),
            ],
        )
        if not save_path:
            if auto_save:
                state.monitor_loss_save_cancelled.set()
                state.save_requested = False
                state.discard_requested = False
                final_status = "Finalizing..."
            else:
                if not was_already_paused:
                    toggle_pause()
                return False
        else:
            state.filename = os.path.splitext(save_path)[0]
            state.save_requested = True
            state.discard_requested = False
            final_status = "Finalizing..."
    else:
        state.save_requested = False
        state.discard_requested = True
        final_status = "Discarding..."
    with state.pause_lock:
        if state.pause_mark is not None:
            pause_end = time.perf_counter()
            state.pause_intervals.append((state.pause_mark, pause_end))
            state.pause_accum += pause_end - state.pause_mark
            state.pause_mark = None
    state.stop_event.set()
    state.pause_event.clear()
    state.recording = False
    state.recording_finishing = True
    state._close_when_session_done = close_when_done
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
    if state._ui_sync_done:
        return
    state._ui_sync_done = True
    state.recording_finishing = False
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
    on_audio_source_selected(audio_var.get())
    if state._session_cleanup_incomplete and not state._close_when_session_done:
        messagebox.showwarning(
            "Restart required",
            "A recording capture worker could not shut down completely.\n\n"
            "The current recording may still have been saved, but "
            "you must restart Screen Recorder before recording again.",
            parent=window
        )
    if status_label.cget("text") in ("Recording", "Finalizing..."):
        set_status("Ready", "#aaaaaa")
    if state._close_when_session_done:
        state._close_when_session_done = False
        state.preview_was_on = False
        preview.preview_enabled.clear()
        window.destroy()
        return
    if state.preview_was_on and not preview.preview_enabled.is_set():
        if not state._session_cleanup_incomplete:
            preview.toggle_preview()
    state.preview_was_on = False
def _poll_session_done():
    if state.session_thread and state.session_thread.is_alive():
        window.after(50, _poll_session_done)
        return
    _ui_sync_after_session()
def close_app():
    if state.recording:
        stop_recording(close_when_done=True)
        return
    if state.recording_finishing:
        state._close_when_session_done = True
        preview.preview_enabled.clear()
        return
    if state.session_thread is not None and state.session_thread.is_alive():
        state._close_when_session_done = True
        preview.preview_enabled.clear()
        return
    preview.preview_enabled.clear()
    if preview.preview_thread is not None and preview.preview_thread.is_alive():
        preview.preview_thread.join(timeout=2.0)
    if preview.preview_thread is not None and preview.preview_thread.is_alive():
        window.after(100, _wait_for_preview_and_close)
        return
    window.destroy()
def _wait_for_preview_and_close():
    if preview.preview_thread is not None and preview.preview_thread.is_alive():
        window.after(100, _wait_for_preview_and_close)
    else:
        window.destroy()
window.protocol("WM_DELETE_WINDOW", close_app)
def toggle_pause():
    if not state.recording:
        return
    with state.pause_lock:
        if state.pause_event.is_set():
            resume_time = time.perf_counter()
            if state.pause_mark is not None:
                state.pause_intervals.append((state.pause_mark, resume_time))
                state.pause_accum += resume_time - state.pause_mark
                state.pause_mark = None
            state.pause_event.clear()
            state.capture_paused.clear()
            pause_btn.config(text="⏸",font=("Arial", 14), fg=ACCENT,
               bg=BUTTON_BG, activebackground=PANEL_ALT, activeforeground=FG,
               relief="flat")
            set_status("Recording", ACCENT)
        else:
            state.pause_mark = time.perf_counter()
            state.pause_event.set()
            pause_btn.config(text="▶", font=("Arial", 14), fg=ACCENT,
               bg=BUTTON_BG, activebackground=PANEL_ALT, activeforeground=FG,
               relief="flat")
            set_status("Paused", AMBER)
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
    toolbar, "◉  Preview", BLUE, preview.toggle_preview, width=10
).pack(side="left", padx=(5, 0))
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
    state.format = FORMAT_MAP[value]
def _resolve_output_resolution(selection, monitor_info):
    if selection == "Native":
        width = int(monitor_info["width"])
        height = int(monitor_info["height"])
    else:
        width, height = QUALITY_MAP[selection]
    width = max(2, int(width) // 2 * 2)
    height = max(2, int(height) // 2 * 2)
    return width, height
def on_quality_selected(value):
    if value == "Native":
        return
    state.output_width, state.output_height = QUALITY_MAP[value]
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
on_format_selected(format_var.get())
on_quality_selected(quality_var.get())
_monitor_entries = monitors._list_monitors()
_monitor_signature_cache = monitors._monitor_signature(_monitor_entries)
if _monitor_entries:
    MONITOR_LABELS = [f"Monitor {i} ({m['width']}x{m['height']})"
                      for i, m in _monitor_entries]
else:
    MONITOR_LABELS = ["Monitor 1 (unknown)"]
monitor_var = tkinter.StringVar(master=window,
                                value=MONITOR_LABELS[0])
def on_monitor_selected(value):
    try:
        n = int(value.split()[1])
    except (IndexError, ValueError):
        return
    if n == preview.selected_monitor_idx:
        return
    preview.selected_monitor_idx = n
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
    global _monitor_entries, MONITOR_LABELS
    global _monitor_signature_cache
    if monitor_entries is None:
        try:
            monitor_entries = monitors._list_monitors()
        except Exception:
            return
    _monitor_entries = list(monitor_entries)
    _monitor_signature_cache = monitors._monitor_signature(_monitor_entries)
    if not _monitor_entries:
        return
    connected_indices = [i for i, _ in _monitor_entries]
    if preview.selected_monitor_idx not in connected_indices:
        preview.selected_monitor_idx = connected_indices[0]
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
            if i == preview.selected_monitor_idx
        ),
        MONITOR_LABELS[0]
    )
    monitor_var.set(selected_label)
_monitor_poll_last_error = 0.0
def _handle_topology_change():
    """Single UI-thread handler for monitor topology changes.

    Both the preview thread (through ``ui.ui_post``) and the periodic
    poll call this, so the dropdown, the signature cache, and DXcam's
    output inventory can never silently disagree: the authoritative
    "handled" signature only advances after a successful DXcam
    inventory refresh. A failed or deferred refresh (recording active,
    cleanup incomplete, DXcam error) leaves the topology pending so a
    later poll retries it. Tk widgets and UI-owned state are touched
    only here, on the Tk main thread.
    """
    try:
        current_entries = monitors._list_monitors()
    except Exception:
        return
    if (
        monitors._monitor_signature(current_entries)
        == _monitor_signature_cache
    ):
        return
    if state.recording or state.recording_finishing:
        return
    if not preview._refresh_dxcam_inventory():
        # Keep the stale signature; a later safe poll will retry.
        return
    _refresh_monitor_dropdown(current_entries)
def _poll_monitor_changes():
    global _monitor_poll_last_error
    now = time.monotonic()
    try:
        current_entries = monitors._list_monitors()
    except Exception:
        if now - _monitor_poll_last_error >= 5.0:
            _monitor_poll_last_error = now
    else:
        _handle_topology_change()
    try:
        window.after(1000, _poll_monitor_changes)
    except tkinter.TclError:
        pass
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
MICROPHONE_LABELS = [
    label for _, label, _ in state.microphone_devices
]
if not MICROPHONE_LABELS:
    MICROPHONE_LABELS = ["No microphone available"]
default_microphone_label = next(
    (
        label
        for device_idx, label, _key in state.microphone_devices
        if device_idx == state.selected_mic_idx
    ),
    MICROPHONE_LABELS[0]
    if state.microphone_devices
    else "No microphone available"
)
microphone_var = tkinter.StringVar(
    master=window,
    value=default_microphone_label
)
def on_microphone_selected(value):
    state.selected_mic_idx = None
    state.selected_mic_key = None
    for device_idx, label, key in state.microphone_devices:
        if label == value:
            state.selected_mic_idx = device_idx
            state.selected_mic_key = key
            return
def on_audio_source_selected(value):
    state.audio_mode = next(
        (
            mode
            for label, mode in AUDIO_MODE_OPTIONS
            if label == value
        ),
        "mic+system"
    )
    mic_state = (
        "normal"
        if state.audio_mode in ("mic", "mic+system")
        and any(idx is not None for idx, _label, _key in state.microphone_devices)
        else "disabled"
    )
    microphone_dropdown.configure(state=mic_state)
    aec_state = "normal" if state.audio_mode == "mic+system" else "disabled"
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
on_microphone_selected(microphone_var.get())
on_audio_source_selected(audio_var.get())
_audio_device_signature = tuple(
    (key, label)
    for _, label, key in state.microphone_devices
)
def _apply_microphone_devices(native_signature=None):
    """Re-scan audio devices and rebuild the microphone dropdown.

    The dropdown is built at import time from ``state.microphone_devices``,
    but that state is populated only after the UI modules finish importing
    (audio imports ui, so ui builds first). The initial build therefore
    always falls back to "No microphone available"; this function rebuilds
    the menu from the real device list. Called once from ``main()`` and by
    the poll whenever the device signature changes (hot-plug).
    """
    global _audio_device_signature
    if not audio._refresh_portaudio_device_list():
        return
    new_devices, new_default = audio._scan_microphones()
    old_selected_key = state.selected_mic_key
    state.microphone_devices = list(new_devices)
    state.default_mic_idx = new_default
    state._native_microphone_signature = (
        audio._get_native_microphone_signature()
        if native_signature is None
        else native_signature
    )
    state.microphone_inventory_dirty.clear()
    _audio_device_signature = tuple(
        (key, label)
        for _, label, key in new_devices
    )
    selected_entry = audio._find_microphone_by_key(
        new_devices,
        old_selected_key
    )
    if selected_entry is not None:
        state.selected_mic_idx = selected_entry[0]
        state.selected_mic_key = selected_entry[2]
        selected_label = selected_entry[1]
    elif old_selected_key is not None:
        state.selected_mic_idx = None
        state.selected_mic_key = old_selected_key
        selected_label = f"{old_selected_key[1]} (disconnected)"
        state.microphone_devices.append((
            None,
            selected_label,
            old_selected_key
        ))
    else:
        selected_entry = next(
            (
                item
                for item in new_devices
                if item[0] == state.default_mic_idx
            ),
            new_devices[0] if new_devices else None
        )
        if selected_entry is not None:
            state.selected_mic_idx = selected_entry[0]
            state.selected_mic_key = selected_entry[2]
            selected_label = selected_entry[1]
        else:
            state.selected_mic_idx = None
            state.selected_mic_key = None
            selected_label = "No microphone available"
    menu = microphone_dropdown["menu"]
    menu.delete(0, "end")
    for idx, label, key in state.microphone_devices:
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
    on_audio_source_selected(audio_var.get())
def _poll_audio_device_changes():
    if (
        not state.recording
        and not state.recording_finishing
        and not (
            state.session_thread is not None
            and state.session_thread.is_alive()
        )
    ):
        native_signature = audio._get_native_microphone_signature()
        if (
            native_signature is not None
            and (
                native_signature != state._native_microphone_signature
                or state.microphone_inventory_dirty.is_set()
            )
        ):
            _apply_microphone_devices(native_signature)
    try:
        window.after(3000, _poll_audio_device_changes)
    except tkinter.TclError:
        pass
def _set_recording_options_enabled(enabled):
    widget_state = "normal" if enabled else "disabled"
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
        widget.configure(state=widget_state)
preview_container = tkinter.Frame(
    window,
    bg=ENTRY_BG,
    width=preview.PREVIEW_W,
    height=preview.PREVIEW_H,
    highlightbackground=BORDER,
    highlightthickness=1,
    bd=0,
)
preview_container.pack_propagate(False)
preview_label = tkinter.Label(preview_container, bg=ENTRY_BG, bd=0)
preview_label.pack(fill="both", expand=True)
preview_photo = None
_last_preview_frame = None
def update_preview():
    global preview_photo, _last_preview_frame
    # Deferred: cv2 is only needed once a preview frame is displayed.
    import cv2
    if not preview.preview_enabled.is_set():
        if preview_photo is not None:
            preview_photo = None
            _last_preview_frame = None
            preview_label.config(image="")
    else:
        with preview.preview_frame_lock:
            frame = preview.preview_frame
        # Only convert when the preview thread produced a new frame;
        # re-converting an unchanged frame wastes a cvtColor +
        # PhotoImage every 30 ms.
        if frame is not None and frame is not _last_preview_frame:
            _last_preview_frame = frame
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            img = Image.fromarray(rgb)
            preview_photo = ImageTk.PhotoImage(img)
            preview_label.config(image=preview_photo)
    window.after(30, update_preview)
def main():
    # Devices were enumerated in the entry point, but the dropdown was
    # built at import time from the (still empty) device list; rebuild it
    # now that the real devices are in state.
    _apply_microphone_devices()
    _poll_monitor_changes()
    _poll_audio_device_changes()
    update_preview()
    _pump_ui_queue()
    try:
        window.mainloop()
    except Exception:
        traceback.print_exc()