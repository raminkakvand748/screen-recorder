"""Tracking and cleanup of temporary recording files."""
import atexit
import os
import shutil

import state


_tempdirs = []
_partial_files = []
def _cleanup_temps():
    active_session = (
        state.session_thread is not None
        and state.session_thread.is_alive()
    )
    if state._session_cleanup_incomplete or active_session:
        if state._session_cleanup_incomplete:
            reason = "cleanup was incomplete"
        else:
            reason = "a recording session is still active"
        return
    for d in list(_tempdirs):
        try:
            shutil.rmtree(d)
        except FileNotFoundError:
            pass
        except Exception:
            pass
    for path in list(_partial_files):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except Exception:
            pass
        if not os.path.exists(path):
            _partial_files.remove(path)
atexit.register(_cleanup_temps)
def _remove_tempdir(tmpdir):
    if not tmpdir:
        return True
    if not os.path.exists(tmpdir):
        if tmpdir in _tempdirs:
            _tempdirs.remove(tmpdir)
        return True
    if state._session_cleanup_incomplete:
        if tmpdir in _tempdirs:
            _tempdirs.remove(tmpdir)
        return False
    try:
        shutil.rmtree(tmpdir)
    except Exception:
        return False
    if os.path.exists(tmpdir):
        return False
    if tmpdir in _tempdirs:
        _tempdirs.remove(tmpdir)
    return True