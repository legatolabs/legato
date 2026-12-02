"""Docker desktops left by a Legato process that was killed (SIGKILL, a crash) are removed by the next one."""
import os
import socket
import subprocess
import sys
import time

import pytest

import legato
from legato import providers

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="not reaped on Windows")
HOST = socket.gethostname()


def _ps(lines: str, returncode: int = 0):
    def run(args, **kw):
        assert args[:2] == ["docker", "ps"] and f"label={providers.OWNER}" in args
        assert "-q" not in args               # docker ignores --format with -q, and the owner is lost
        return subprocess.CompletedProcess(args, returncode, stdout=lines, stderr="")
    return run


@pytest.fixture
def removed(monkeypatch):
    calls = []
    monkeypatch.setattr(providers.subprocess, "Popen", lambda args, **kw: calls.append(args))
    monkeypatch.setattr(providers, "_alive", lambda pid: pid in (111, 222))
    return calls


def test_desktops_whose_process_is_gone_are_removed(removed):
    ps = _ps(f"aaa {HOST}:999\nbbb {HOST}:111\nccc {HOST}:998\n")
    assert providers.reap_orphans(ps) == ["aaa", "ccc"]
    assert removed == [["docker", "rm", "-f", "aaa", "ccc"]]


def test_desktops_of_live_processes_other_machines_and_this_one_are_kept(removed):
    ps = _ps(f"aaa {HOST}:111\nbbb other-host:999\nccc {HOST}:{os.getpid()}\nddd {HOST}:\neee\n")
    assert providers.reap_orphans(ps) == [] and removed == []


def test_a_host_name_with_a_colon_still_matches(removed, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "a:b")
    assert providers.reap_orphans(_ps("aaa a:b:999\nbbb b:999\n")) == ["aaa"]


@pytest.mark.parametrize("run", [_ps("", returncode=1), _ps("aaa x:999\n", returncode=1)])
def test_nothing_is_removed_when_docker_cannot_list(removed, run):
    assert providers.reap_orphans(run) == [] and removed == []


@pytest.mark.parametrize("error", [FileNotFoundError("docker"), subprocess.TimeoutExpired("docker", 10)])
def test_a_missing_or_stuck_docker_is_not_an_error(removed, error):
    def run(args, **kw):
        raise error
    assert providers.reap_orphans(run) == [] and removed == []


def test_a_live_process_of_another_user_counts_as_alive(monkeypatch):
    def kill(pid, sig):
        raise PermissionError
    monkeypatch.setattr(providers.os, "kill", kill)
    assert providers._alive(1)


def test_a_process_that_is_gone_is_not_alive(monkeypatch):
    def kill(pid, sig):
        raise ProcessLookupError
    monkeypatch.setattr(providers.os, "kill", kill)
    assert not providers._alive(12345)


def test_each_docker_desktop_is_labeled_with_its_process_and_starting_one_reaps(monkeypatch):
    runs, reaped = [], []
    monkeypatch.setattr(providers, "_ensure_within", lambda image, clock: None)
    monkeypatch.setattr(providers, "reap_orphans", lambda: reaped.append(True))

    def run(self, args, **kw):
        runs.append(args)
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="stop here")
    monkeypatch.setattr(providers._Clock, "run", run)
    with pytest.raises(legato.DesktopStartError, match="stop here"):
        providers.docker(64, 40)
    i = runs[0].index("--label")
    assert runs[0][i + 1] == f"{providers.OWNER}={HOST}:{os.getpid()}"
    for _ in range(100):
        if reaped:
            break
        time.sleep(0.01)
    assert reaped == [True]
