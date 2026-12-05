"""Temporary idle-sleep requests for runs on this computer's display."""
from __future__ import annotations

import os
import sys
from contextlib import ExitStack
from functools import lru_cache
from typing import Callable



def _mac_activity() -> Callable[[], None]:
    from Foundation import NSActivityIdleDisplaySleepDisabled, NSActivityIdleSystemSleepDisabled, NSProcessInfo
    info = NSProcessInfo.processInfo()
    token = info.beginActivityWithOptions_reason_(NSActivityIdleSystemSleepDisabled | NSActivityIdleDisplaySleepDisabled,
                                                  "Legato is running a task on this Mac")
    return lambda: info.endActivity_(token)


@lru_cache(maxsize=1)
def _windows_api():
    """Bind the native ABI once. ctypes caches POINTER(Context) for the life of the interpreter."""
    import ctypes as c
    from ctypes import wintypes as w

    # REASON_CONTEXT has a union. The detailed reason determines its native size even when using a simple string.
    class Detail(c.Structure):
        _fields_ = [("module", w.HMODULE), ("reason_id", w.ULONG), ("count", w.ULONG), ("strings", c.POINTER(w.LPWSTR))]

    class Reason(c.Union):
        _fields_ = [("detail", Detail), ("simple", w.LPWSTR)]

    class Context(c.Structure):
        _fields_ = [("version", w.ULONG), ("flags", w.DWORD), ("reason", Reason)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.PowerCreateRequest.argtypes = [c.POINTER(Context)]
    kernel.PowerCreateRequest.restype = w.HANDLE
    kernel.PowerSetRequest.argtypes = kernel.PowerClearRequest.argtypes = [w.HANDLE, c.c_int]
    kernel.PowerSetRequest.restype = kernel.PowerClearRequest.restype = w.BOOL
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL

    return kernel, Context, Reason


def _windows_activity() -> Callable[[], None]:
    import ctypes as c
    kernel, Context, Reason = _windows_api()

    def checked(call, *args):
        if not call(*args):
            raise c.WinError(c.get_last_error())

    context = Context(0, 1, Reason(simple="Legato is running a task on this PC"))
    handle = kernel.PowerCreateRequest(c.byref(context))
    if handle == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    with ExitStack() as requests:
        requests.callback(checked, kernel.CloseHandle, handle)
        for kind in (0, 1):  # PowerRequestDisplayRequired, PowerRequestSystemRequired
            checked(kernel.PowerSetRequest, handle, kind)
            requests.callback(checked, kernel.PowerClearRequest, handle, kind)
        return requests.pop_all().close


def keep_awake() -> Callable[[], None] | None:
    """Hold one OS request that keeps this computer awake (LocalEnv.keep_awake), and return its release; None where
    there is nothing to ask, or with LEGATO_KEEP_AWAKE=off. OS handles/tokens are independent across concurrent runs.
    An unavailable power service prints a line and returns None: it should not prevent the task from running."""
    if os.environ.get("LEGATO_KEEP_AWAKE", "").lower() in ("0", "off", "no", "false"):
        return None
    try:
        if sys.platform == "darwin":
            return _mac_activity()
        if sys.platform == "win32":
            return _windows_activity()
    except Exception as error:
        print(f"legato: could not keep this computer awake: {error}", file=sys.stderr)
    return None
