import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from isis_monitor.config import DEFAULT_BEAMS, BeamTargetConfig
from isis_monitor.daemon_state import DaemonState

INSTRUMENTS = ["PEARL", "WISH"]
DIAMOND = BeamTargetConfig("Diamond", "", (0, 10, 250), unit="mA", feed="diamond")  # a beam on a feed of its own


def test_snapshot_is_a_copy_of_what_is_saved():
    state = DaemonState()
    state.update_beam_state("TS1", 45.0, "medium")
    state.update_mcr_news("Breaking News")
    state.update_health("daemon", "running")

    snap = state.snapshot()
    assert snap["mcr_news"] == "Breaking News"
    assert snap["beam_states"]["TS1"]["current"] == 45.0
    assert "health" not in snap  # live state, not saved: it describes this run's connections
    assert "history" not in snap  # saved as samples, separately
    snap["beam_states"]["TS1"]["current"] = 999.0
    assert state.beam_states["TS1"]["current"] == 45.0


def test_each_beams_feed_has_a_health():
    assert "diamond" not in DaemonState().health
    assert DaemonState(beams=(*DEFAULT_BEAMS, DIAMOND)).health == {**DaemonState().health, "diamond": "unknown"}


def test_history_sampling_and_trimming():
    state = DaemonState()
    state.update_health("beam", "connected")
    state.update_beam_state("TS1", 150.0, "high")
    ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert state.sample_all_currents(ts) == [(ts, "TS1", 150.0, "high")]  # the others have no reading yet
    assert state.history["TS1"][-1] == (ts, 150.0, "high")

    # Unknown beams are ignored.
    state.append_beam_sample("Nope", 1.0, "low")
    state.update_beam_state("Nope", 1.0, "low")
    assert "Nope" not in state.history and "Nope" not in state.beam_states

    now = datetime.now(timezone.utc)
    for minutes in (30, 20, 10, 0):
        state.append_beam_sample("TS2", float(minutes), "low", ts=now - timedelta(minutes=minutes))
    state.trim_history_before(now - timedelta(minutes=15))
    assert [v for _, v, _ in state.history["TS2"]] == [10.0, 0.0]
    assert not state.history["TS1"]  # 2026-01-01 is before the cutoff too


def test_restore_from_snapshot():
    state = DaemonState(instrument_names=INSTRUMENTS)
    views = {"WISH": {"format": 2, "run_name": "Run 7"}, "PEARL": {"format": 2, "run_name": ""}}
    state.instruments = lambda: views  # the trackers' state
    state.update_mcr_news("Restored News")
    state.update_beam_state("Muons", 2.0, "low")
    snap_json = json.dumps(state.snapshot())
    assert json.loads(snap_json)["instruments"] == views

    # MERLIN is new and PEARL was removed from the config since the snapshot;
    # the entries are the trackers' to check (see InstrumentTracker.from_snapshot).
    restored = DaemonState(instrument_names=["WISH", "MERLIN"])
    restored.restore_from_snapshot_json(snap_json)
    assert restored.mcr_news == "Restored News"
    assert restored.beam_states["Muons"] == {"current": 2.0, "power": "unknown"}  # not yet live
    assert restored.saved_instruments == {"WISH": views["WISH"]}
    restored.restore_from_snapshot_json(json.dumps({"instruments": ["junk"]}))
    assert restored.saved_instruments == {}


@pytest.mark.parametrize("raw", [
    None,
    "",
    "{bad_json: True",
    "[]",  # JSON, but not a snapshot
    json.dumps({"beam_states": ["TS1"]}),
    '{"beam_states": {"TS1": {"current": 1%s}, "TS2": {"current": NaN}}}' % ("0" * 400),
    '{"mcr_news": 1%s}' % ("0" * 5000),  # past Python's limit on integer digits
    json.dumps({"beam_states": {"TS1": "high", "TS2": {"current": "lots"}}}),
    json.dumps({"mcr_news": "Old News"}),  # from before run completions were saved
    json.dumps({"run_completions": {"not": "a list"}}),
])
def test_unusable_snapshots_leave_the_state_as_it_was(raw):
    """Nothing in a corrupt or partial snapshot should crash or wipe what's there."""
    state = DaemonState(instrument_names=INSTRUMENTS)
    state.update_mcr_news("Old News")
    state.update_beam_state("TS1", 150.0, "high")
    state.record_run_completed("PEARL", datetime.now(timezone.utc), "1", 10.0)
    before = state.snapshot()
    state.restore_from_snapshot_json(raw)
    assert state.snapshot() == before


def test_an_announced_push_site_outage_survives_a_snapshot():
    state = DaemonState()
    assert state.snapshot()["push_down_since"] is None
    since = datetime(2026, 12, 28, 22, 10, tzinfo=timezone.utc)
    state.push_down_since = since
    for saved, expected in ((state.snapshot(), since), ({"push_down_since": None}, None),
                            ({}, None),  # from before 2.2.0
                            ({"push_down_since": "junk"}, None), ({"push_down_since": 5}, None)):
        restored = DaemonState()
        restored.restore_from_snapshot_json(json.dumps(saved))
        assert restored.push_down_since == expected


def test_run_completions_are_recorded_and_totalled_for_configured_instruments():
    state = DaemonState(instrument_names=INSTRUMENTS)
    now = datetime.now(timezone.utc)
    state.record_run_completed("PEARL", now - timedelta(hours=30), "1", 10.0)  # outside 24h window
    state.record_run_completed("PEARL", now - timedelta(hours=1), "2", 20.0)
    state.record_run_completed("PEARL", now, "", 5.5)
    state.record_run_completed("WISH", now, "3", 10.0)
    state.record_run_completed("MERLIN", now, "1", 10.0)  # not configured
    assert [name for _, name, _, _ in state.run_completions] == ["PEARL", "PEARL", "PEARL", "WISH"]

    since = now - timedelta(hours=24)
    assert state.runs_completed_since(since, ["PEARL", "MERLIN"]) == {"PEARL": (2, 25.5), "MERLIN": (0, 0.0)}
    assert state.runs_completed_since(since, []) == {}


def test_recent_run_completions_survive_a_snapshot():
    now = datetime.now(timezone.utc)
    state = DaemonState(instrument_names=INSTRUMENTS)
    state.record_run_completed("PEARL", now - timedelta(hours=25), "1", 10.0)  # too old to keep
    state.record_run_completed("PEARL", now - timedelta(hours=2), "2", 10.0)
    state.record_run_completed("WISH", now - timedelta(hours=1), "3", 10.0)

    snap = state.snapshot()
    assert len(snap["run_completions"]) == 2
    # WISH has since been removed from the config.
    restored = DaemonState(instrument_names=INSTRUMENTS[:1])
    restored.restore_from_snapshot_json(json.dumps(snap))
    assert list(restored.run_completions) == [(now - timedelta(hours=2), "PEARL", "2", 10.0)]


def test_old_and_malformed_run_completions_are_not_restored(caplog):
    now = datetime.now(timezone.utc)
    state = DaemonState(instrument_names=INSTRUMENTS)
    with caplog.at_level(logging.WARNING):
        state.restore_from_snapshot_json(json.dumps({"run_completions": [
            [(now - timedelta(hours=30)).isoformat(), "PEARL", "1", 1.0],
            ["not a time", "PEARL", "1", 1.0],
            [now.isoformat(), ["unhashable"], "1", 1.0],
            [now.isoformat(), "PEARL", "1", "NaN"],
            [now.isoformat(), "PEARL", "1"],  # no µA·h
            [now.isoformat(), "PEARL", 1.0],  # an older entry, without a run number
            [now.isoformat(), "PEARL", 1, 1.0],  # a run number that isn't text
            [now.isoformat(), "PEARL", "1", 10**400],  # too large for a float
            "junk",
            [(now - timedelta(minutes=5)).replace(tzinfo=None).isoformat(), "WISH", "2", 1.0],  # naive means UTC
        ]}))
    assert [(name, number) for _, name, number, _ in state.run_completions] == [("WISH", "2")]
    assert "Skipped 8 malformed run completion(s)" in caplog.text


def test_beams_are_unknown_while_the_beam_feed_is_down():
    state = DaemonState()
    state.update_health("beam", "connected")
    state.update_beam_state("TS1", 150.0, "high")

    state.update_health("beam", "disconnected")
    assert state.beam_states["TS1"] == {"current": 150.0, "power": "unknown"}
    assert state.health["beam"] == "disconnected"

    state.update_health("beam", "reconnecting")
    state.update_health("beam", "connected")
    assert state.beam_states["TS1"]["power"] == "unknown"  # until PVWS re-sends it
    state.update_beam_state("TS1", 150.0, "high")
    assert state.beam_states["TS1"]["power"] == "high"
    state.update_health("mcr", "disconnected")  # other components leave beams alone
    assert state.beam_states["TS1"]["power"] == "high"


@pytest.mark.parametrize("component, unknown", [
    ("beam", {"TS1", "TS2", "Muons"}), ("diamond", {"Diamond"}), ("mcr", set()), ("daemon", set())])
def test_a_feed_going_down_leaves_the_beams_on_others_known_and_sampled(component, unknown):
    state = DaemonState(beams=(*DEFAULT_BEAMS, DIAMOND))
    for feed in ("beam", "diamond"):
        state.update_health(feed, "connected")
    for beam in state.beam_states:
        state.update_beam_state(beam, 5.0, "low")
    state.update_health(component, "disconnected")
    assert {beam for beam, s in state.beam_states.items() if s["power"] == "unknown"} == unknown
    assert {beam for _, beam, _, _ in state.sample_all_currents()} == state.beam_states.keys() - unknown


def test_a_beams_mode_is_unknown_once_its_feed_goes_down_and_is_not_saved():
    state = DaemonState(beams=(*DEFAULT_BEAMS, DIAMOND))
    state.update_health("diamond", "connected")
    state.beam_modes["Diamond"] = "User"
    state.update_health("beam", "disconnected")  # another feed
    assert state.beam_modes == {"Diamond": "User"} and "User" not in json.dumps(state.snapshot())
    state.update_health("diamond", "disconnected")
    state.update_health("diamond", "connected")
    assert state.beam_modes == {}  # until PVWS re-sends it


def test_a_beam_whose_feed_has_no_health_is_not_sampled():
    state = DaemonState(beams=(DIAMOND,))
    state.update_beam_state("Diamond", 300.0, "high")
    assert state.sample_all_currents() == [] and not state.history["Diamond"]


def test_a_snapshot_restores_only_the_configured_beams():
    state = DaemonState(beams=(*DEFAULT_BEAMS, DIAMOND))
    state.update_beam_state("Diamond", 300.0, "high")
    raw = json.dumps(state.snapshot())
    for beams, restored in (((DIAMOND,), {"Diamond": {"current": 300.0, "power": "unknown"}}),
                            (DEFAULT_BEAMS, DaemonState().beam_states)):
        state = DaemonState(["PEARL"], beams)
        state.restore_from_snapshot_json(raw)
        assert state.beam_states == restored
        assert state.instrument_names == {"PEARL"}  # positional, as the push site's tests/make_monitor_payloads.py passes it
