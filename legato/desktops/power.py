"""Temporary idle-sleep requests for runs on this computer's display."""
from __future__ import annotations

import os
import sys
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from typing import Callable, Iterator

from legato.desktops.env import Env
from legato.desktops.local import LocalEnv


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


@contextmanager
def awake_for_run(env: Env) -> Iterator[None]:
    """Hold one OS request for this run. OS handles/tokens are independent across concurrent runs."""
    release = None
    if isinstance(env, LocalEnv) and os.environ.get("LEGATO_KEEP_AWAKE", "").lower() not in ("0", "off", "no", "false"):
        try:
            if sys.platform == "darwin":
                release = _mac_activity()
            elif sys.platform == "win32":
                release = _windows_activity()
        except Exception as error:  # an unavailable power service should not prevent the task from running
            print(f"legato: could not keep this computer awake: {error}", file=sys.stderr)
    try:
        yield
    finally:
        if release is not None:
            try:
                release()
            except Exception as error:  # preserve the task result if the OS fails during cleanup
                print(f"legato: could not release the keep-awake request: {error}", file=sys.stderr)
