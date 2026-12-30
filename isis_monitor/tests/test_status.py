import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from isis_monitor.config import (
    DEFAULT_BEAMS,
    DIAMOND_BEAM,
    BeamTargetConfig,
    InstrumentConfig,
)
from isis_monitor.daemon_state import DaemonState
from isis_monitor.instrument import InstrumentTracker
from isis_monitor.runs import RunInfo
from isis_monitor.status import (
    HISTORY_POINTS,
    MAX_INSTRUMENTS,
    MAX_TITLE,
    _cells,
    build,
    render_text,
)
from isis_monitor.tests.helpers import fake_channel

NOW = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)


def state_with(*instruments):
    state = DaemonState(instrument_names=[i.instrument.name for i in instruments])
    state.instruments = lambda: {i.instrument.name: i.view() for i in instruments}
    return state


def tracker(name="PEARL", **config):
    return InstrumentTracker(InstrumentConfig(name, 130.0, "TS1", **config), fake_channel(), lambda b: "high", 15)


def in_run(t, title="Run 1", counts=-1.0, number="00127921", state="RUNNING"):
    """`t` with run `number` under way."""
    t.runs.run = RunInfo(number, title, NOW, None, 0, 130.0, 0, last_counts=counts)
    t.runs.run_number, t.runs.run_state = number, state
    return t


def test_beams_news_and_health():
    state = state_with()
    assert build(state, {}, 60, NOW)["mcr"] == {"news": "", "seen_at": None}  # not the placeholder
    state.update_beam_state("TS1", 152.34, "high")
    state.update_mcr_news("Beam on.")
    state.update_health("beam", "connected")
    status = build(state, {"TS1": NOW - timedelta(hours=1)}, 60, NOW)
    ts1, ts2 = status["beams"][:2]
    assert (ts1["current"], ts1["power"], ts1["since"]) == (152.34, "high", "2026-10-13T11:00:00+00:00")
    assert (ts2["current"], ts2["power"], ts2["since"]) == (None, "unknown", None)  # not 0: no reading yet
    assert [(b["name"], b["unit"]) for b in status["beams"]] == [("TS1", "µA"), ("TS2", "µA"), ("Muons", "µA")]
    assert status["mcr"]["news"] == "Beam on." and status["mcr"]["seen_at"]
    assert status["health"] == {"daemon": "starting", "beam": "connected", "mcr": "unknown"}
    assert (status["v"], status["kind"], status["interval_s"]) == (1, "status", 60)


def test_history_is_24h_in_10_minute_bins_on_fixed_boundaries():
    state = state_with()
    now = NOW + timedelta(minutes=3)  # 12:03, so the last bin is 12:00-12:10, still filling
    for at, current, power in ((-24 * 60, 1.0, "low"),  # too old
                               (-9, 0.0, "off"), (-8, 50.0, "high"), (-5, 100.0, "high"),  # 11:51-11:55
                               (1, 20.0, "low"), (3.01, 21.0, "low")):  # 12:01, and just after now (jitter)
        state.history["TS1"].append((NOW + timedelta(minutes=at), current, power))
    values = build(state, {}, 60, now)["beams"][0]["history"]["values"]
    assert len(values) == HISTORY_POINTS
    assert values[-1] == [20.5, "low"]
    assert values[-2] == [50.0, "high"]  # mean, and the most common power
    assert values[-3] == [None, "unknown"] and values[0] == [None, "unknown"]
    assert build(state, {}, 60, now + timedelta(minutes=5))["beams"][0]["history"]["values"] == values


def test_instruments_come_from_the_trackers():
    pearl = in_run(tracker(auto_counts=True), "x" * 300, 65.256, "00127921")  # as the PV pads it
    pearl.runs.rb = "2610403"
    wish = tracker("WISH")
    # E.g. MERLIN's IOC or the gateway is down: not the last counts as if live.
    merlin = in_run(tracker("MERLIN"), counts=50.0, state="")
    (p, w, m) = build(state_with(pearl, wish, merlin), {}, 60, NOW)["instruments"]
    assert p == {"name": "PEARL", "beam": "TS1", "run_number": "127921", "run_state": "RUNNING",
                 "title": "x" * MAX_TITLE, "started_at": "2026-10-13T12:00:00+00:00", "counts": 65.26, "target": 130.0, "auto": True,
                 "rb": "2610403"}
    assert w["counts"] is None  # nothing read yet
    assert m["counts"] is None  # while its run state is unknown


def test_a_long_status_stays_within_the_push_sites_limits():
    """20 instruments with the longest titles and news; the site takes up to 64 KB."""
    trackers = [tracker(f"INSTRUMENT{n:02d}") for n in range(20)]
    for t in trackers:
        in_run(t, "é" * 300, 1234.5678)
    state = state_with(*trackers)
    state.update_mcr_news("é" * 1000)
    for name in state.history:
        for minutes in range(0, 24 * 60, 1):
            state.history[name].append((NOW - timedelta(minutes=minutes), 123.456, "medium"))
    assert len(json.dumps(build(state, {}, 60, NOW), ensure_ascii=False).encode()) < 48 * 1024

    # Instruments past the site's limit are left out.
    trackers = [tracker(f"I{n}") for n in range(MAX_INSTRUMENTS + 1)]
    assert len(build(state_with(*trackers), {}, 60, NOW)["instruments"]) == MAX_INSTRUMENTS


def test_every_string_fits_the_push_sites_limits():
    """A longer one would make the site refuse the whole status."""
    long = "x" * 2000
    pearl = in_run(tracker("P" * 40), long + "\ud800", number=long, state=long)
    pearl.runs.rb, pearl.beam_target = long, long
    state = state_with(pearl)
    state.beam_modes["TS1"] = long
    state.mcr_news = long
    status = build(state, {}, 60, NOW)
    (inst,) = status["instruments"]
    assert (len(inst["name"]), len(inst["beam"]), len(inst["run_number"]), len(inst["run_state"]),
            len(inst["rb"]), len(inst["title"]), len(status["mcr"]["news"])) == (32, 16, 32, 32, 32, 200, 1000)
    assert [len(b["mode"] or "") for b in status["beams"]] == [16, 0, 0]
    json.dumps(status, ensure_ascii=False).encode()  # no lone surrogates


def test_render_text_shows_beams_instruments_and_news_in_local_time():
    state = state_with(tracker(auto_counts=True), tracker("WISH", channel="instrument"))
    pearl = state.instruments()["PEARL"]
    state.instruments = lambda: {"PEARL": {**pearl, "run_name": "y" * 50, "run_number": "127921",
                                           "run_state": "RUNNING", "counts": 65.2},
                                 "WISH": {"beam_target": "TS1"}}
    state.update_beam_state("TS1", 152.34, "high")
    state.update_mcr_news("Beam on")
    for minutes, current in ((-60, 100.0), (-50, 200.0)):  # two of the last 48 half-hours; the rest are gaps
        state.history["TS1"].append((NOW + timedelta(minutes=minutes), current, "high"))
    text = render_text(build(state, {"TS1": NOW - timedelta(hours=1)}, 60, NOW))
    lines = text.splitlines()
    assert lines[0].startswith("ISIS Beam Monitor v") and "at Tue 13 Oct 13:00:00 (daemon starting" in lines[0]
    assert lines[2].startswith("TS1     152.3 µA  high    since 12:00  ··") and lines[2].endswith("·▁█·")  # the last half-hour has none yet
    assert lines[3] == "TS2         ? µA  unknown"  # no data for 24h
    state.history["Muons"].append((NOW - timedelta(minutes=5), 0.0, "off"))
    assert render_text(build(state, {}, 60, NOW)).splitlines()[4].endswith("··_")  # off isn't a gap
    assert lines[7].split()[:5] == ["PEARL", "TS1", "127921", "RUNNING", "65.2/≈130"] and lines[7].endswith("y" * 39 + "…")
    assert lines[8].split() == ["WISH", "TS1", "-", "?", "?"]
    assert lines[-2:] == [f"MCR news (since {state.mcr_news_at.astimezone(ZoneInfo('Europe/London')):%a %d %b %H:%M}):",
                          "Beam on"]


def awkward_status():
    """Long names, a title of one long word, unknown values, wide characters and a URL in the news."""
    names = ("PEARL", "WISH", "A-LONG-INSTRUMENT-NAME-OF-32-CHR", "MERLIN")
    state = state_with(*(tracker(name, auto_counts=name == "PEARL") for name in names))
    view = {**state.instruments()["PEARL"], "run_number": "00127921", "run_state": "RUNNING", "counts": 65.2}
    state.instruments = lambda: {
        "PEARL": {**view, "run_name": "Bi2Te3 at 1.5 K and 12.0 GPa, second loading, long count"},
        "WISH": {"beam_target": "TS1"},
        names[2]: {**view, "run_state": "S" * 32, "run_name": "x" * 60},
        "MERLIN": {**view, "counts": 12345.6, "target": 20000.0, "run_name": "\u4e2d\u6587\u6837\u54c1 \U0001f600 e\u0301"}}
    state.update_beam_state("TS1", 1152.34, "high")
    state.update_mcr_news("Beam is off for the ion source change, back by about 18:00.\n\nSee https://www.isis.stfc.ac.uk/" + "z" * 40)
    for i in range(1, HISTORY_POINTS):  # off for the first half, then a gap, then rising
        if i < 72 or i >= 90:
            state.history["TS1"].append((NOW - timedelta(minutes=10 * (HISTORY_POINTS - i)), 0.0 if i < 72 else float(i), "high"))
    return build(state, {"TS1": NOW - timedelta(hours=1)}, 60, NOW)


@pytest.mark.parametrize("columns", [35, 40, 50, 60, 80])
def test_render_text_on_a_narrow_terminal_splits_no_word_and_drops_nothing(columns):
    status = awkward_status()
    text = render_text(status, columns)
    lines = text.splitlines()
    assert all(len(line.split()) == 1 for line in lines if _cells(line) > columns)  # one word wider than the terminal
    assert "TS1   1152.3 µA high    since 12:00" in text and "TS2       ? µA unknown" in text
    spark = lines[next(i for i, line in enumerate(lines) if line.startswith("TS1")) + 1]
    assert len(spark) == {35: 29, 40: 36}.get(columns, 48)
    assert spark[0] == "_" and spark[-1] in "█·" and "··" in spark and spark.strip("_").startswith("·")  # still 24h, zeros and gap
    lost = set(render_text(status).split()) - set(text.split())
    assert {w for w in lost if "…" not in w and not set(w) <= set("·_▁▂▃▄▅▆▇█")} == {"Instrument", "Run", "State", "Title"}
    assert "Bi2Te3 at 1.5 K and 12.0 GPa, second loading, long count" in " ".join(text.split())  # not cut
    assert "  " + "x" * 60 in lines
    assert ("RUNNING\n  65.2/≈130 µA·h\n" if columns < 60 else "RUNNING  65.2/≈130 µA·h\n") in text
    assert "WISH  TS1  run -  state ?" in text
    assert "\n\nSee" in text  # the news keeps its line breaks


@pytest.mark.parametrize("text, cells", [
    ("", 0), ("65.2/≈130 µA·h", 14), ("▁█…", 3), ("\u4e2d\u6587", 4), ("\U0001f600", 2), ("e\u0301", 1), ("\uff21", 2)])
def test_cells_counts_terminal_columns(text, cells):
    assert _cells(text) == cells


def test_render_text_is_wide_wherever_it_fits():
    status = awkward_status()
    wide = render_text(status)
    needs = max(_cells(line) for line in wide.split("\nMCR news")[0].splitlines())
    assert render_text(status, needs) == wide != render_text(status, needs - 1)  # however long the news


def beams_status(beams):
    """A status with `beams`, each at 40 since 12:00 UK time but for TS2 (unknown)."""
    state = DaemonState(beams=beams)
    for beam in state.beam_states.keys() - {"TS2"}:
        state.update_beam_state(beam, 40.0, "medium")
    return build(state, dict.fromkeys(state.beam_states, NOW - timedelta(hours=1)), 60, NOW)


@pytest.mark.parametrize("columns, expected", [
    (0, ["TS1      40.0 µA  medium  since 12:00", "TS2         ? µA  unknown", "Muons    40.0 µA  medium  since 12:00"]),
    (40, ["TS1    40.0 µA medium  since 12:00", "TS2       ? µA unknown", "Muons  40.0 µA medium  since 12:00"])])
@pytest.mark.parametrize("sends_unit", [True, False])  # False: a daemon from before it did
def test_render_text_of_the_isis_beams(columns, expected, sends_unit):
    status = beams_status(DEFAULT_BEAMS)
    if not sends_unit:
        for beam in status["beams"]:
            del beam["unit"]
    lines = render_text(status, columns).splitlines()
    assert lines[lines.index("") + 1:][:4] == [*expected, ""]


def test_a_beam_with_a_longer_name_and_another_unit():
    status = beams_status((*DEFAULT_BEAMS, BeamTargetConfig("Diamond", "", (0, 10, 250), unit="mA", feed="diamond")))
    assert [(b["name"], b["unit"]) for b in status["beams"]][3:] == [("Diamond", "mA")]
    assert render_text(status).splitlines()[2:6] == [
        "TS1        40.0 µA  medium  since 12:00",
        "TS2           ? µA  unknown",
        "Muons      40.0 µA  medium  since 12:00",
        "Diamond    40.0 mA  medium  since 12:00"]
    assert "\nTS1      40.0 µA medium  since 12:00\n" in render_text(status, 40)
    assert "\nDiamond  40.0 mA medium  since 12:00\n" in render_text(status, 40)


def test_render_text_shows_a_beams_mode_if_it_has_one():
    status = beams_status((*DEFAULT_BEAMS, DIAMOND_BEAM))
    assert [b["mode"] for b in status["beams"]] == [None] * 4
    without = {columns: render_text(status, columns) for columns in (0, 40, 60)}
    assert "mode" not in "".join(without.values())
    for beam in status["beams"]:
        del beam["mode"]  # as from an older daemon
    assert {columns: render_text(status, columns) for columns in without} == without

    diamond = status["beams"][3]
    diamond["mode"] = "Mach. Dev."
    for columns, line, shown in ((0, "Diamond    40.0 mA  medium  since 12:00", "  mode: Mach. Dev."),
                                 (40, "Diamond  40.0 mA medium  since 12:00", "\nmode: Mach. Dev."),
                                 (60, "Diamond  40.0 mA medium  since 12:00", " mode: Mach. Dev.")):
        assert render_text(status, columns) == without[columns].replace(line, line + shown) != without[columns]
    diamond["history"]["values"][-1] = [40.0, "medium"]
    assert render_text(status).splitlines()[5].endswith("·▄  mode: Mach. Dev.")  # after the sparkline
    diamond.update(current=None, power="unknown", since=None)
    assert "\nDiamond     ? mA unknown mode: Mach. Dev.\n" in render_text(status, 60)
