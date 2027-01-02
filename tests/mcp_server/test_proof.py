"""legato.mcp_server.proof: which screenshot goes with a finished task's answer, and what its caption says."""
from __future__ import annotations

import pytest

pytest.importorskip("mcp")
from legato.loop import plan  # noqa: E402
from legato.mcp_server import proof  # noqa: E402

SHOTS = [b"the shop", b"price 51.77 and 22 left", b"price 51.77", b"a search"]           # oldest first
LAST = b"nothing found"


@pytest.fixture(autouse=True)
def read(monkeypatch):
    """A reader whose screenshots are their own text. Returns the ones it read."""
    seen: list = []
    monkeypatch.setattr(plan, "read_lines", lambda png: seen.append(png) or [(png.decode(), None)])
    return seen


@pytest.mark.parametrize("answer, shot, caption", [
    ("It costs £51.77.", SHOTS[2], "Shows 51.77"),                                  # the newest one that shows it
    ("It costs £51.77 and 22 are in stock.", SHOTS[1], "Shows 51.77 and 22"),
    ("It costs £51.77, 22 left, 103.54 for two.", SHOTS[1], "Shows 51.77 and 22"),  # a total is on no screen
    ("It costs £99.99.", LAST, "The last screen"), ("It is in stock: 3 left.", LAST, "The last screen"),
    ("It costs 1.77 or 51.", LAST, "The last screen")])                              # parts of other numbers
def test_the_picture_shows_the_answers_figures(answer, shot, caption):
    assert proof.pick(SHOTS, LAST, answer)[:2] == (shot, caption)


@pytest.mark.parametrize("answer, task, doubt", [
    ("It costs £15.40.", "Find the price", "15.40 is not on any screen it saw. Check before you rely on it."),
    ("£15.40, and 103.54 for two; 22 left.", "", "15.40 and 103.54 are not on any screen it saw. Check before you rely on it."),
    ("It costs £51.77 and 22 are left.", "", ""), ("It costs £99.", "Is it still £99?", ""), ("It is in stock.", "", "")])
def test_a_figure_that_is_on_no_screen_is_said(answer, task, doubt):
    assert proof.pick(SHOTS, LAST, answer, task)[2] == doubt


def test_there_is_no_doubt_when_not_every_screen_was_read():
    assert proof.pick(SHOTS, LAST, "It costs £15.40.", limit_s=-1)[2] == ""          # out of time
    assert proof.pick([b"x"] * proof.KEEP, LAST, "It costs £15.40.")[2] == ""        # the run may have had more


def test_a_thousands_comma_makes_no_difference():
    assert proof.pick([b"1,250 people"], LAST, "There are 1250 people.")[1:] == ("Shows 1250", "")


def test_an_answer_with_no_figures_reads_nothing(read):
    assert proof.pick(SHOTS, LAST, "It is in stock.") == (LAST, "The last screen", "") and read == []


def test_it_stops_when_the_time_is_up(read):
    assert proof.pick(SHOTS, LAST, "It costs £51.77.", limit_s=-1) == (LAST, "The last screen", "") and read == [LAST]


def test_without_a_reader_or_a_last_screen_it_is_the_newest_there_is(monkeypatch):
    def none(png):
        raise RuntimeError("no text reader")
    monkeypatch.setattr(plan, "read_lines", none)
    assert proof.pick(SHOTS, LAST, "It costs £51.77.") == (LAST, "The last screen", "")
    assert proof.pick(SHOTS, None, "It costs £51.77.") == (SHOTS[-1], "The last screen", "")
    assert proof.pick([], None, "It costs £51.77.") == (None, "", "")
