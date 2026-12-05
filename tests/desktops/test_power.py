"""Idle-sleep requests belong to the local task that opened them."""
from contextlib import ExitStack
import sys
import threading
from unittest.mock import Mock

import pytest

from legato import Harness
from legato.desktops import power
from legato.desktops.background import BackgroundEnv
from legato.desktops.env import Env
from legato.desktops.local import LocalEnv
from legato.rl.fake import tiny_png


@pytest.fixture
def mac_tokens(monkeypatch):
    active, started = set(), []

    def acquire():
        token = object()
        active.add(token)
        started.append(token)
        return lambda: active.remove(token)

    monkeypatch.delenv("LEGATO_KEEP_AWAKE", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(power, "_mac_activity", acquire)
    return active, started


@pytest.mark.parametrize("outcome", ["max_steps", "cancelled", "error"])
def test_harness_holds_request_through_local_run(mac_tokens, outcome):
    active, started = mac_tokens
    cancel = threading.Event()

    def screenshot():
        assert len(active) == 1
        if outcome == "error":
            raise OSError("capture failed")
        if outcome == "cancelled":
            cancel.set()
        return tiny_png(0)

    env = object.__new__(LocalEnv)
    Env.__init__(env, screenshot)
    h = Harness("model", "http://unused")
    res = h.run("task", env, max_steps=int(outcome == "cancelled"), cancel=cancel, raise_desktop_errors=False)
    assert res.status == outcome
    assert not active and len(started) == 1


def test_mac_app_releases_its_request_on_stop(mac_tokens, tmp_path):
    from legato.app_engine import Run, StopNow
    from test_app_engine import FakeHarness, FakeLink
    active, started = mac_tokens

    def stop():
        assert len(active) == 1
        raise StopNow()

    env = object.__new__(LocalEnv)
    Env.__init__(env, stop)
    app = Run(FakeLink(), {"task": "t", "runs_dir": str(tmp_path)}, env_factory=lambda _: env, harness=FakeHarness([]))
    assert app()["status"] == "stopped"
    assert not active and len(started) == 1


def test_overlapping_background_runs_and_unmanaged_desktops(mac_tokens, monkeypatch):
    active, started = mac_tokens
    env = object.__new__(BackgroundEnv)
    with ExitStack() as first, power.awake_for_run(Env(lambda: b"")):
        first.enter_context(power.awake_for_run(env))
        with power.awake_for_run(env):
            assert len(active) == 2
            first.close()  # the older run ends while the newer one is still working
            assert active == {started[-1]}
    monkeypatch.setenv("LEGATO_KEEP_AWAKE", "off")
    with power.awake_for_run(env):
        assert not active and len(started) == 2


def test_unavailable_power_service_leaves_desktop_usable(mac_tokens, monkeypatch, capsys):
    def unavailable():
        raise OSError("power service offline")
    monkeypatch.setattr(power, "_mac_activity", unavailable)
    with power.awake_for_run(object.__new__(LocalEnv)):
        pass
    assert "power service offline" in capsys.readouterr().err


@pytest.mark.parametrize("fail_second", [True, False])
def test_windows_clears_only_successful_requests_then_closes_handle(monkeypatch, fail_second):
    import ctypes
    monkeypatch.setattr(power, "_windows_api", power._windows_api.__wrapped__)
    kernel = Mock()
    kernel.PowerCreateRequest.return_value = 47
    kernel.PowerSetRequest.side_effect = [True, not fail_second]
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: kernel, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(ctypes, "WinError", OSError, raising=False)
    if fail_second:
        with pytest.raises(OSError):
            power._windows_activity()
    else:
        release = power._windows_activity()
        kernel.CloseHandle.assert_not_called()
        release()
    assert [(name, args) for name, args, _ in kernel.mock_calls[1:]] == [
        ("PowerSetRequest", (47, 0)), ("PowerSetRequest", (47, 1)),
        *([] if fail_second else [("PowerClearRequest", (47, 1))]),
        ("PowerClearRequest", (47, 0)), ("CloseHandle", (47,)),
    ]
