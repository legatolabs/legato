"""The built-in screen compares visible logical pixels, then encodes the exact returning grab."""
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from legato.desktops.env import DesktopError
from legato.desktops.local import LocalEnv
from legato.desktops.visual_wait import wait_visual


SIZE = (24, 16)


class Screen:
    monitors = [{}, {"left": 0, "top": 0}]

    def __init__(self, frames, scale=1):
        self.frames, self.scale, self.reads = iter(frames), scale, 0

    def grab(self, _monitor):
        self.reads += 1
        inside, outside = next(self.frames)
        image = Image.new("RGB", SIZE)
        image.putpixel((3, 3), (inside, 0, 0))
        image.putpixel((18, 12), (0, outside, 0))
        image = image.resize(tuple(n * self.scale for n in SIZE), Image.Resampling.NEAREST)
        return SimpleNamespace(size=image.size, bgra=image.tobytes("raw", "BGRX"))


def local(grabber):
    gui = SimpleNamespace(size=lambda: SIZE)
    return LocalEnv(gui=gui, grabber=grabber, fixed_wait_s=0, confirm=None)


def wait(env, baseline, **kwargs):
    ticks = []
    return wait_visual(env, baseline, until="change", clock=lambda: sum(ticks),
                       sleep=ticks.append, **kwargs)


@pytest.mark.parametrize("scale", [1, 2])
@pytest.mark.parametrize("times_out", [True, False])
def test_region_encodes_once_and_returns_current_full_frame(scale, times_out, monkeypatch):
    last = (0 if times_out else 255, 209)
    sequence = [(0, 0), (0, 71), (0, 127), last]
    screen = Screen(sequence, scale)
    env = local(screen)
    before = env.observe().screenshot
    expected = local(Screen([last], scale)).observe().screenshot
    encode = env._encode_png
    encoded = []
    def save(image):
        encoded.append(image.size)
        return encode(image)
    monkeypatch.setattr(env, "_encode_png", save)
    result = wait(env, before, region=[1, 1, 8, 8], timeout_s=.1)
    assert result.status == ("unchanged" if times_out else "changed")
    assert result.obs.screenshot == expected and encoded == [SIZE] and screen.reads == 4
    assert env.last["obs_s"] >= 0


def test_resized_region_returns_full_new_geometry():
    screen = Screen([(0, 0), (255, 0)])
    env = local(screen)
    baseline = env.observe().screenshot
    env.size = (12, 8)
    result = wait(env, baseline, region=[1, 1, 3, 3])
    assert result.status == "geometry_changed" and screen.reads == 2
    assert Image.open(BytesIO(result.obs.screenshot)).size == (12, 8)


@pytest.mark.parametrize("override", ["observe", "_shot", "subclass", "background"])
def test_preserves_observer_and_capture_boundaries(override):
    # Redaction or session checks in a provider must run on every observation.
    screen = Screen([(0, 0)])
    env = local(screen)
    baseline = env.observe()
    if override == "observe":
        env.observe = lambda: baseline
    elif override == "_shot":
        env._shot = lambda: baseline.screenshot
    elif override == "background":
        from legato.desktops.background import BackgroundEnv
        env = object.__new__(BackgroundEnv)
        env._shot = lambda: baseline.screenshot
    else:
        class Guarded(LocalEnv):
            def observe(self):
                return baseline
        env = object.__new__(Guarded)
    calls = []
    def on_owner(read):
        calls.append(1)
        return read()
    result = wait(env, baseline.screenshot, timeout_s=.1, capture_on=on_owner)
    assert result.status == "unchanged" and result.obs.screenshot == baseline.screenshot
    assert screen.reads == 1 and len(calls) == 3


def test_guest_verifies_console_before_each_observation(monkeypatch):
    from legato import mac_vm

    screen = Screen([(0, 0)] * 4)
    guest = mac_vm.GuestScreen(gui=SimpleNamespace(size=lambda: SIZE), grabber=screen, confirm=None)
    checks = []
    def verify():
        checks.append(True)
        if len(checks) == 3:
            raise RuntimeError("console user changed")
    monkeypatch.setattr(mac_vm, "verify_console", verify)
    baseline = guest.observe().screenshot
    with pytest.raises(RuntimeError, match="console user changed"):
        wait(guest, baseline, timeout_s=.1)
    assert len(checks) == 3 and screen.reads == 2


def test_cancelled_local_capture_never_encodes_or_recaptures(monkeypatch):
    screen = Screen([(0, 0), (255, 0)])
    env = local(screen)
    baseline = env.observe().screenshot
    monkeypatch.setattr(env, "_encode_png", lambda _: pytest.fail("cancelled frame was encoded"))
    def cancel():
        if screen.reads == 2:
            raise InterruptedError("cancelled")
    with pytest.raises(InterruptedError, match="cancelled"):
        wait(env, baseline, check_cancel=cancel)
    assert screen.reads == 2


def test_local_capture_error_preserves_reason():
    env = local(Screen([(0, 0)]))
    baseline = env.observe().screenshot
    def fail(*args):
        raise OSError("capture permission denied")
    env.sct.grab = fail
    with pytest.raises(DesktopError, match="capture permission denied"):
        wait(env, baseline)
