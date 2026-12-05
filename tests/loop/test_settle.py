"""legato.desktops.settle.Waiter(background=True): the wait leaves out the cells that move on their own."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from legato.desktops.axwait import busy_probe  # noqa: E402
from legato.desktops.settle import LOCAL_RULES, Waiter  # noqa: E402

N = 100          # cells in the grid


class Screen:
    """A grid of N cells on a fake clock. `spin` cells change every frame (a spinner); the action changes `hit`
    cells until `busy_until`."""

    def __init__(self, spin=(0,), hit=(50,)):
        self.t, self.frame, self.spin, self.hit, self.busy_until = 0.0, 0, set(spin), set(hit), -1.0

    def clock(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s

    def act(self, busy_s: float) -> None:
        self.busy_until = self.t + busy_s

    def shot(self) -> tuple:
        self.frame += 1
        busy = self.t < self.busy_until
        return tuple(f"s{self.frame}" if i in self.spin else (f"h{self.frame}" if busy and i in self.hit else "x")
                     for i in range(N))


def waiter(scr: Screen, **kw) -> Waiter:
    return Waiter(scr.shot, rules=LOCAL_RULES, clock=scr.clock, sleep=scr.sleep, **kw)


def test_a_spinner_no_longer_holds_the_wait_to_its_cap():
    scr = Screen()
    w = waiter(scr, background=True)
    w.prime()
    assert w.moving == frozenset({0})
    for _ in range(3):
        scr.act(0.3)                                  # the click's own change lasts 0.3 s
        t = scr.t
        w.settle("click")
        assert scr.t - t < 1.0                        # 0.3 s of change + 0.4 s quiet, not the 2 s cap
    assert w.capped == 0 and w.left_out == 3 and w.moving == frozenset({0})


def test_without_background_the_same_spinner_runs_every_wait_to_the_cap():
    scr = Screen()
    w = waiter(scr)
    w.prime()                                         # a no-op without background
    scr.act(0.3)
    t = scr.t
    w.settle("click")
    assert scr.t - t >= 2.0 and w.capped == 1


def test_a_change_outside_the_moving_cells_is_still_waited_for():
    scr = Screen()
    w = waiter(scr, background=True)
    w.prime()
    scr.act(1.2)                                      # a slow redraw elsewhere
    t = scr.t
    w.settle("click")
    assert scr.t - t >= 1.2 + 0.4 - 0.05


def test_too_much_motion_leaves_nothing_out():
    scr = Screen(spin=range(20))                     # 20% of the screen moving: a video
    w = waiter(scr, background=True)
    w.prime()
    assert w.moving == frozenset()
    scr.act(0.1)
    w.settle("click")
    assert w.capped == 1


def test_cells_that_stop_moving_are_watched_again():
    scr = Screen()
    w = waiter(scr, background=True)
    w.prime()
    scr.spin = set()                                  # the spinner stops
    scr.act(0.1)
    w.settle("click")
    assert w.moving == frozenset()


def test_the_first_wait_learns_when_there_was_no_prime():
    scr = Screen()
    w = waiter(scr, background=True)
    scr.act(0.1)
    w.settle("click")                                 # nothing known yet: exact, so the spinner holds it to the cap
    assert w.capped == 1 and w.moving == frozenset({0})
    scr.act(0.1)
    t = scr.t
    w.settle("click")
    assert scr.t - t < 1.0 and w.capped == 1


def test_a_plain_digest_turns_background_off():
    t = [0.0]
    w = Waiter(lambda: "same", rules=LOCAL_RULES, clock=lambda: t[0],
               sleep=lambda s: t.__setitem__(0, t[0] + s), background=True)
    w.prime()
    assert w.background is False
    w.settle("click")
    assert w.capped == 0 and w.left_out == 0


def test_a_burst_of_drawing_is_waited_for_while_an_animation_beside_it_is_not():
    # a music player on a real Mac: its bottom bar moved in every frame (3.4% of the screen) while a page drew in after a click
    scr = Screen(spin=range(5), hit=range(10, 30))
    w = waiter(scr, background=True, max_moving=0.1)
    w.prime()
    assert w.moving == frozenset(range(5))
    scr.act(0.25)                                     # 20% of the screen redraws for 0.25 s
    t = scr.t
    w.settle("click")
    assert 0.25 + 0.4 - 0.05 <= scr.t - t < 1.0 and w.moving == frozenset(range(5))
    assert w.last["capped"] is False and w.last["left_out"] == 5 and w.last["moved"] == 20


def test_the_wait_records_what_it_saw():
    scr = Screen()
    w = waiter(scr, background=True)
    scr.act(0.1)
    w.settle("click")
    assert w.last["capped"] is True and w.last["left_out"] == 0 and w.last["still_moving"] == 1


# A click that opens a dialog: the wait holds while the app is loading it, and costs an idle app nothing.
class Dialog:
    """A menu fades out until `fade_s`, the sheet then holds still, and the dialog is drawn at `dialog_s`. The app
    answers nothing from the click until `loaded_s`, or during each of `spells` (start, end) when given; asking it
    then costs the probe's whole timeout."""

    def __init__(self, fade_s=0.3, dialog_s=1.0, loaded_s=0.9, timeout_s=0.1, spells=None):
        self.t, self.fade_s, self.dialog_s, self.loaded_s, self.timeout_s = 0.0, fade_s, dialog_s, loaded_s, timeout_s
        self.spells = ((0.0, loaded_s),) if spells is None else tuple(spells)
        self.grabs, self.asked = 0, []

    def clock(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s

    def shot(self) -> str:
        self.grabs += 1
        if self.t < self.fade_s:
            return f"menu fading {self.grabs}"
        return "dialog" if self.t >= self.dialog_s else "sheet"

    def busy(self) -> bool:
        self.asked.append(round(self.t, 2))
        if any(start <= self.t < end for start, end in self.spells):
            self.t += self.timeout_s
            return True
        return False


def test_without_the_probe_the_wait_returns_the_frame_from_before_the_dialog():
    scr = Dialog()                                    # 0.7 s of stillness before the dialog, 0.4 s of quiet allowed
    assert waiter(scr).settle("click") == "sheet"
    assert scr.t < scr.dialog_s


def test_the_wait_holds_while_the_app_is_loading_the_dialog():
    scr = Dialog()
    w = waiter(scr, busy=scr.busy)
    assert w.settle("click") == "dialog"
    assert scr.dialog_s + 0.4 <= scr.t < 2.0          # the dialog, then the usual quiet time; not the cap
    assert w.held == 1 and w.capped == 0 and w.report()["held_by_busy_app"] == 1


def test_quiet_time_starts_over_when_the_app_answers_so_a_late_paint_is_still_caught():
    scr = Dialog(loaded_s=0.6, dialog_s=0.95)         # the app answers 0.35 s before its window is drawn
    assert waiter(scr, busy=scr.busy).settle("click") == "dialog"


def test_an_idle_app_costs_the_wait_nothing():
    plain, probed = Dialog(dialog_s=9.0), Dialog(dialog_s=9.0, loaded_s=0.0)
    waiter(plain).settle("click")
    w = waiter(probed, busy=probed.busy)
    w.settle("click")
    assert (probed.t, probed.grabs) == (plain.t, plain.grabs) and w.held == 0


def test_a_slow_first_reply_leaves_time_for_the_dialog_to_paint():
    scr = Dialog(fade_s=0.0, dialog_s=0.60)

    def busy():
        scr.asked.append(scr.t)
        scr.sleep(0.10)
        return len(scr.asked) == 1

    w = waiter(scr, busy=busy)
    assert w.settle("click") == "dialog"
    assert len(scr.asked) == 2 and w.capped == 0


def test_the_probe_is_not_asked_while_the_screen_is_still_changing():
    scr = Dialog(loaded_s=0.0, dialog_s=9.0)
    waiter(scr, busy=scr.busy).settle("click")
    assert scr.asked and min(scr.asked) >= scr.fade_s


def test_an_app_that_never_answers_ends_the_wait_at_the_cap():
    scr = Dialog(loaded_s=99.0, dialog_s=99.0)
    w = waiter(scr, busy=scr.busy)
    assert w.settle("click") == "sheet"
    assert 2.0 <= scr.t <= 2.0 + 0.05 + scr.timeout_s + 1e-9      # cap + one poll + one probe
    assert w.capped == 1 and w.held == 1


def test_an_app_that_is_busy_on_and_off_costs_one_busy_spell_not_the_cap():
    spells = [(k * 0.6, k * 0.6 + 0.5) for k in range(10)]            # busy 0.5 s of every 0.6 s, for its own reasons
    scr = Dialog(fade_s=0.0, dialog_s=99.0, spells=spells)
    w = waiter(scr, busy=scr.busy)
    assert w.settle("click") == "sheet"
    assert scr.t <= 0.5 + 0.4 + 0.1                   # the first spell, then the usual quiet time
    assert w.held == 1 and w.capped == 0 and max(scr.asked) <= 0.55  # not asked again once it had answered


def test_a_busy_spell_that_starts_after_the_screen_went_still_is_still_waited_for():
    scr = Dialog(dialog_s=1.2, spells=[(0.5, 1.1)])   # still from 0.3 s; the app starts loading the dialog at 0.5 s
    assert waiter(scr).settle("click") == "sheet"
    scr = Dialog(dialog_s=1.2, spells=[(0.5, 1.1)])
    assert waiter(scr, busy=scr.busy).settle("click") == "dialog"


CANNOT_COMPLETE, API_DISABLED = -25204, -25211


class AX:
    """ApplicationServices and Quartz as the probe uses them. `answer` is (error, seconds the request took)."""
    kAXErrorCannotComplete = CANNOT_COMPLETE
    kCGWindowListOptionOnScreenOnly, kCGNullWindowID = 1, 0

    def __init__(self, answer, windows=({"kCGWindowOwnerPID": 77, "kCGWindowLayer": 0},)):
        self.answer, self.windows, self.t, self.timeouts = answer, list(windows), 0.0, []

    def clock(self) -> float:
        return self.t

    def CGWindowListCopyWindowInfo(self, option, window):
        return self.windows

    def AXUIElementCreateApplication(self, pid):
        return pid

    def AXUIElementSetMessagingTimeout(self, app, seconds):
        self.timeouts.append((app, seconds))

    def AXUIElementCopyAttributeValue(self, app, name, out):
        if isinstance(self.answer, Exception):
            raise self.answer
        err, took = self.answer
        self.t += took
        return err, None


def probe(ax: AX):
    return busy_probe(timeout_s=0.1, clock=ax.clock, AS=ax, quartz=ax)


def test_an_app_that_does_not_answer_within_the_timeout_is_busy():
    ax = AX((CANNOT_COMPLETE, 0.1))
    assert probe(ax)() is True and ax.timeouts == [(77, 0.1)]         # asked the front window's owner


def test_answers_and_immediate_refusals_are_not_busy():
    assert probe(AX((0, 0.0004)))() is False                          # an idle app
    assert probe(AX((CANNOT_COMPLETE, 0.001)))() is False             # no Accessibility in that app: fails at once
    assert probe(AX((API_DISABLED, 0.0)))() is False                  # this process has no Accessibility access
    assert probe(AX((0, 0.0), windows=()))() is False                 # nothing in front
    assert probe(AX(RuntimeError("no window server")))() is False
