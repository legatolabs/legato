"""Hardware-free checks for the macOS overlap observer."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from seat_overlap_monitor import SeatMonitor, _MacSource, _display_for_window, _file_url_matches


class FakeSource:
    pid = 731

    def __init__(self):
        self.front = self.pid
        self.field_focused = True
        self.value = ""
        self.keys = 10
        self.record = None

    def focus(self):
        return self.front, self.field_focused

    def pump(self):
        pass

    def subscribe(self, record):
        self.record = record
        return lambda: setattr(self, "record", None)

    def snapshot(self):
        return {"online_display_ids": [1], "safari_windows": {11: 1, 12: None}}

    def field_length(self):
        return len(self.value)

    def has_marker(self, marker):
        return self.value == marker

    def key_downs(self):
        return self.keys


def test_records_observed_input_focus_and_even_short_lived_display_events():
    source = FakeSource()
    with SeatMonitor(Path("scratch.txt"), "marker42", interval=60, source=source) as monitor:
        assert monitor.baseline["safari_windows"] == {11: 1, 12: None}
        monitor.begin_overlap()
        source.record("added", 2)
        assert monitor.marker_length() == 0
        source.value = "marker42\n"
        assert monitor.marker_length() == 9
        assert not monitor.marker_ready()
        source.value = "marker42"
        assert monitor.marker_ready()
        source.keys += 8
        monitor.end_overlap()
        with pytest.raises(RuntimeError, match="No active"):
            monitor.marker_length()
        source.record("removed", 2)
        assert monitor.snapshot()["online_display_ids"] == monitor.baseline["online_display_ids"]

        for source.front, source.field_focused in ((42, False), (None, False), (source.pid, False)):
            monitor._sample()
    report = monitor.report()
    assert report["foreground_samples"] == 4
    assert report["foreign_front_samples"] == 1
    assert report["unknown_front_samples"] == 1
    assert report["focus_errors"] == 3
    assert report["overlap_marker_observed"] is True
    assert report["overlap_key_downs"] == 8
    assert report["display_events"] == [{"kind": "added", "display_id": 2}, {"kind": "removed", "display_id": 2}]
    assert "marker42" not in str(report)
    assert source.record is None


def test_refuses_early_marker_and_records_absent_marker_or_absent_input():
    source = FakeSource()
    with SeatMonitor(Path("scratch.txt"), "random42", source=source) as monitor:
        source.value = "random42"
        with pytest.raises(RuntimeError, match="still be empty"):
            monitor.begin_overlap()
        source.value = ""
        monitor.begin_overlap()
        monitor.end_overlap()
        assert monitor.report()["overlap_marker_observed"] is False
        assert monitor.report()["overlap_key_downs"] == 0
        with pytest.raises(RuntimeError, match="No active"):
            monitor.end_overlap()


def test_unsubscribe_on_snapshot_failure(monkeypatch):
    source = FakeSource()
    def unavailable():
        raise RuntimeError("snapshot unavailable")
    monkeypatch.setattr(source, "snapshot", unavailable)
    with pytest.raises(RuntimeError, match="snapshot unavailable"):
        with SeatMonitor(Path("scratch.txt"), "token", source=source):
            pytest.fail("sampling should not have started")
    assert source.record is None


def test_window_must_be_fully_inside_one_display():
    displays = {1: (0, 0, 100, 100), 2: (100, -10, 80, 80)}
    assert _display_for_window((101, 0, 20, 20), displays) == 2
    assert _display_for_window((80, 5, 35, 20), displays) is None
    assert _display_for_window((101, 0, 0, 20), displays) is None
    displays[3] = displays[2]
    assert _display_for_window((101, 0, 20, 20), displays) is None


def test_quartz_snapshot_keeps_offscreen_ids_and_ignores_other_apps():
    source = _MacSource.__new__(_MacSource)
    source.pid = 123
    source.pump = lambda: None
    source.apps = SimpleNamespace(runningApplicationsWithBundleIdentifier_=lambda _: [
        SimpleNamespace(processIdentifier=lambda: 555)])
    rect = SimpleNamespace(origin=SimpleNamespace(x=0, y=0), size=SimpleNamespace(width=800, height=600))
    row = {"kCGWindowLayer": 0, "kCGWindowOwnerPID": 555, "kCGWindowNumber": 8,
           "kCGWindowBounds": {"X": 20, "Y": 20, "Width": 600, "Height": 400}, "kCGWindowIsOnscreen": True}
    source.q = SimpleNamespace(
        CGGetOnlineDisplayList=lambda *args: (0, (1,), 1), CGDisplayBounds=lambda _: rect,
        kCGWindowListOptionAll=0, kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda *args: [row, {**row, "kCGWindowOwnerPID": 123, "kCGWindowNumber": 13},
                                                   {**row, "kCGWindowIsOnscreen": False, "kCGWindowNumber": 12}])
    assert source.snapshot() == {"online_display_ids": [1], "safari_windows": {8: 1, 12: None}}
    source.q.CGWindowListCopyWindowInfo = lambda *args: [row]
    with pytest.raises(RuntimeError, match="missing"):
        source.snapshot()


def test_counts_completed_add_remove_callbacks_and_unsubscribes():
    source = _MacSource.__new__(_MacSource)
    source.pump = lambda: None
    callbacks = []
    source.q = SimpleNamespace(kCGDisplayBeginConfigurationFlag=1, kCGDisplayAddFlag=16, kCGDisplayRemoveFlag=32,
                               CGDisplayRegisterReconfigurationCallback=lambda f, info: callbacks.append(f) or 0,
                               CGDisplayRemoveReconfigurationCallback=lambda f, info: callbacks.remove(f) or 0)
    observed = []
    unsubscribe = source.subscribe(lambda event, did: observed.append((event, did)))
    for flag in (1, 1 | 16, 16, 8, 32):
        callbacks[0](77, flag, None)
    assert observed == [("added", 77), ("removed", 77)]
    unsubscribe()
    assert not callbacks


def test_text_verification_checks_identity_before_reading_any_characters(tmp_path):
    chosen = (tmp_path / "selected doc.txt").resolve()
    assert _file_url_matches(chosen.as_uri(), chosen)
    assert not _file_url_matches("file://otherhost" + chosen.as_posix(), chosen)
    source = _MacSource.__new__(_MacSource)
    source.pid = 7
    source.focus = lambda: (7, False)  # Right app, different document.
    with pytest.raises(RuntimeError, match="dedicated TextEdit"):
        source.has_marker("token")


def test_marker_rejects_unexpected_extra_characters_before_reading_text():
    source = _MacSource.__new__(_MacSource)
    source.pid = 7
    source.field = object()
    source.focus = lambda: (7, True)
    def attr(field, key):
        assert field is source.field and key == "AXNumberOfCharacters"
        return len("token\n")
    source._attr = attr
    assert not source.has_marker("token")


def test_reads_only_marker_sized_range_from_the_bound_field():
    source = _MacSource.__new__(_MacSource)
    source.pid, source.field = 7, object()
    source.focus = lambda: (7, True)
    seen = []
    def attr(field, name):
        assert field is source.field and name == "AXNumberOfCharacters"
        return 5
    source._attr = attr
    source.cf = SimpleNamespace(CFRangeMake=lambda offset, length: (offset, length))
    source.ax = SimpleNamespace(kAXValueCFRangeType=21, AXValueCreate=lambda kind, span: span,
                                AXUIElementCopyParameterizedAttributeValue=lambda *args:
                                seen.append(args) or (0, "token"))
    assert source.has_marker("token")
    assert seen == [(source.field, "AXStringForRange", (0, 5), None)]


def test_gap_includes_time_after_last_sample_but_not_after_shutdown(monkeypatch):
    import seat_overlap_monitor
    now = [100.]
    monkeypatch.setattr(seat_overlap_monitor, "time", SimpleNamespace(monotonic=lambda: now[0]))
    with SeatMonitor(Path("scratch.txt"), "token", interval=60, source=FakeSource()) as monitor:
        now[0] = 100.25
        monitor._sample()
        now[0] = 102.
        assert monitor.report()["max_sample_gap_s"] == 1.75
    now[0] = 500.
    assert monitor.report()["max_sample_gap_s"] == 1.75
