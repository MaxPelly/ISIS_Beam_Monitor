import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from isis_monitor.config import DEFAULT_BEAMS, DIAMOND_BEAM, AppConfig
from isis_monitor.daemon import build_channels
from isis_monitor.daemon_state import DaemonState
from isis_monitor.messages import get_timezone
from isis_monitor.notifiers import Notifier, TeamsNotifier, WebhookNotifier
from isis_monitor.storage import SQLiteStateStore
from isis_monitor.summary import (
    LAST_SENT_KEY,
    TargetSummary,
    compute_summary,
    daily_summary_loop,
)
from isis_monitor.tests.helpers import SECRET, fake_channel

# ---------------------------------------------------------------------------
# compute_summary
# ---------------------------------------------------------------------------

def test_compute_summary_uptime_counts_on_samples_in_the_window():
    t0 = datetime(2026, 9, 23, 0, 0, tzinfo=timezone.utc)
    assert compute_summary({"TS1": []}, since=t0)["TS1"] == TargetSummary(0.0, 0, timedelta(0), "", coverage_pct=0.0)
    in_and_out = [(t0, 10.0, "off"), (t0 + timedelta(hours=25), 10.0, "high")]
    assert compute_summary({"TS1": in_and_out}, since=t0 + timedelta(hours=24))["TS1"].uptime_pct == 100.0
    unknown = [(t0, 10.0, "unknown"), (t0 + timedelta(minutes=1), 10.0, "unknown")]
    assert compute_summary({"TS1": unknown}, since=t0)["TS1"].uptime_pct == 0.0  # unknown counts as off


def test_compute_summary_counts_trips_and_longest_streak():
    t0 = datetime(2026, 9, 23, 0, 0, tzinfo=timezone.utc)
    powers = ["high", "high", "off", "high", "high", "high", "off"]
    samples = [(t0 + timedelta(minutes=i), 10.0, p) for i, p in enumerate(powers)]
    summary = compute_summary({"TS1": samples}, since=t0)["TS1"]
    assert summary.trips == 2
    assert summary.longest_on_streak == timedelta(minutes=3)
    assert summary.uptime_pct == pytest.approx(5 / 7 * 100)
    assert len(summary.sparkline) == 60


def test_compute_summary_sparkline_spans_the_whole_day():
    """A day of 1-minute samples: off for the first 12 hours, then on. The
    sparkline shows both halves, not just the last 60 minutes."""
    t0 = datetime(2026, 9, 23, 0, 0, tzinfo=timezone.utc)
    samples = [(t0 + timedelta(minutes=i), 0.0 if i < 720 else 100.0, "off" if i < 720 else "high")
               for i in range(1440)]
    sparkline = compute_summary({"TS1": samples}, since=t0)["TS1"].sparkline
    assert sparkline == " " * 30 + "█" * 30


def test_compute_summary_coverage_counts_missing_samples():
    t0 = datetime(2026, 9, 23, 0, 0, tzinfo=timezone.utc)
    # 6 samples at 1-minute intervals over a 10-minute window: the feed was
    # down for the rest, which counts against coverage but not uptime.
    samples = [(t0 + timedelta(minutes=i), 150.0, "high") for i in range(6)]
    summary = compute_summary({"TS1": samples}, since=t0, until=t0 + timedelta(minutes=10))["TS1"]
    assert summary.uptime_pct == 100.0
    assert summary.coverage_pct == 60.0

    full = compute_summary({"TS1": samples}, since=t0, until=t0 + timedelta(minutes=5))["TS1"]
    assert full.coverage_pct == 100.0  # capped
    fast = compute_summary(
        {"TS1": samples}, since=t0, until=t0 + timedelta(minutes=10), sample_interval=30.0
    )["TS1"]
    assert fast.coverage_pct == 30.0


def test_compute_summary_on_streak_does_not_span_a_feed_gap():
    t0 = datetime(2026, 9, 23, 0, 0, tzinfo=timezone.utc)
    hour_on = [(t0 + timedelta(minutes=i), 150.0, "high") for i in range(61)]
    after_gap = [(ts + timedelta(hours=7), cur, power) for ts, cur, power in hour_on]
    summary = compute_summary({"TS1": hour_on + after_gap}, since=t0)["TS1"]
    assert summary.longest_on_streak == timedelta(hours=1)
    assert summary.trips == 0
    # A restart's short gap (a couple of missed samples) doesn't end it.
    restart = [(ts + timedelta(minutes=63), cur, power) for ts, cur, power in hour_on]
    assert compute_summary({"TS1": hour_on + restart}, since=t0)["TS1"].longest_on_streak == timedelta(hours=2, minutes=3)


# ---------------------------------------------------------------------------
# daily_summary_loop
# ---------------------------------------------------------------------------

TICKS = 5  # clock reads before run_summary stops the loop


async def run_summary(store, state=None, now=None, channel=None, **overrides):
    """Run daily_summary_loop briefly with its clock stopped at `now` (default: the
    real time), so a run can't straddle midnight; summary_time defaults to that minute.
    Returns the channel, a fake one unless given."""
    now = now or datetime.now(timezone.utc)
    overrides.setdefault("summary_time", now.astimezone(get_timezone()).strftime("%H:%M"))
    channel = channel or fake_channel("Beam")
    stop_event = asyncio.Event()
    reads = 0

    def read_clock(tz):  # stops the loop after a few ticks
        nonlocal reads
        reads += 1
        if reads >= TICKS:
            stop_event.set()
        return now.astimezone(tz)

    with patch("isis_monitor.summary.SUMMARY_CHECK_INTERVAL", 0.001), \
            patch("isis_monitor.summary.datetime", MagicMock(now=read_clock)):
        await daily_summary_loop(AppConfig(**overrides), state or DaemonState(), store, channel, stop_event)
    return channel


def sent(channel, teams):
    """What a fake channel was given for Teams, or for phones (teams=False)."""
    return [c.args[0] for c in channel.broadcast.call_args_list if c.kwargs == {"teams": teams}]


@pytest.fixture
def store(tmp_path):
    store = SQLiteStateStore(tmp_path / "summary.db")
    yield store
    store.close()


def noon():
    """Midday local time, in whatever display timezone is current."""
    return datetime(2026, 6, 1, 12, 0, tzinfo=get_timezone())


@pytest.mark.parametrize("summary_time, cards", [
    ("12:00", 3),
    # A slow tick that steps past the target minute must still send today's
    # summary rather than silently waiting for tomorrow (regression guard).
    ("11:59", 3),
    ("12:01", 0),
])
async def test_daily_summary_loop_sends_one_card_per_target_once_summary_time_is_reached(store, summary_time, cards):
    state = DaemonState()
    for beam in state.history:
        state.history[beam].append((noon() - timedelta(hours=1), 10.0, "high"))
    channel = await run_summary(store, state, now=noon(), summary_time=summary_time)
    # Once per target, though several ticks elapsed: the last-sent date dedupes to once a day.
    assert [n.beam for n in sent(channel, teams=True)] == ["TS1", "TS2", "Muons"][:cards]
    assert [n.title for n in sent(channel, teams=False)] == ["Daily beam summary"] * bool(cards)


async def test_daily_summary_reports_the_days_history(store):
    state = DaemonState()
    for i in range(24):  # hourly: on for 12 hours, off for 6, then on
        off = 12 <= i < 18
        state.history["TS1"].append((noon() - timedelta(hours=24 - i), 0.0 if off else 100.0, "off" if off else "high"))
    channel = await run_summary(store, state, now=noon(), sample_interval=3600.0)
    facts = dict(sent(channel, teams=True)[0].facts)
    assert (facts["Uptime"], facts["Trips"], facts["Longest continuous on"]) == ("75%", "1", "12h 0m")
    assert facts["Sparkline"].strip() == "█" * 12 + " " * 6 + "█" * 6
    (phones,) = sent(channel, teams=False)
    assert phones.text.splitlines()[0] == "TS1: 75% up, 1 trip"


async def test_daily_summary_last_sent_date_is_kept_across_restarts(tmp_path):
    """Restarting the daemon after summary_time doesn't send the day's cards a
    second time; a corrupt saved date is taken as not sent today."""
    now = datetime.now(timezone.utc)
    store = SQLiteStateStore(tmp_path / "summary.db")
    store.save_snapshot(LAST_SENT_KEY, "yesterday-ish")
    for expected in (4, 0):  # 3 cards for Teams, 1 for phones
        assert (await run_summary(store, now=now)).broadcast.call_count == expected
        assert store.load_snapshot(LAST_SENT_KEY) == now.astimezone(get_timezone()).date().isoformat()
        store.close()
        store = SQLiteStateStore(tmp_path / "summary.db")
    store.close()


async def test_daily_summary_counts_runs_only_on_instruments_using_that_target(store):
    state = DaemonState(instrument_names=["PEARL", "EMU"])
    state.instruments = lambda: {"PEARL": {"beam_target": "TS1"}, "EMU": {"beam_target": "Muons"}}  # trackers' views
    now = datetime.now(timezone.utc)
    state.record_run_completed("PEARL", now, "1", 60.0)
    state.record_run_completed("PEARL", now, "2", 70.0)
    state.record_run_completed("EMU", now, "3", 5.0)
    state.record_run_completed("EMU", now - timedelta(hours=30), "4", 5.0)  # outside the window
    channel = await run_summary(store, state)
    cards = {n.beam: dict(n.facts) for n in sent(channel, teams=True)}
    assert {beam: facts["Runs in last 24h"] for beam, facts in cards.items()} == {"TS1": "2", "TS2": "0", "Muons": "1"}
    assert (cards["TS1"]["PEARL"], cards["Muons"]["EMU"]) == ("2 runs, 130.0 µA·h", "1 run, 5.0 µA·h")
    assert "EMU" not in cards["TS1"]
    # No beam samples, but phones still hear of the runs.
    (phones,) = sent(channel, teams=False)
    assert phones.facts == [("PEARL", "2 runs, 130.0 µA·h"), ("EMU", "1 run, 5.0 µA·h")]


async def test_daily_summary_loop_survives_database_errors(store, caplog):
    """A transient SQLite error at load or save time is logged, not fatal."""
    import sqlite3
    real_run = store.run

    async def failing_run(fn, *args):
        if fn.__name__ in ("_load_last_sent", "save_snapshot"):
            raise sqlite3.OperationalError("database is locked")
        return await real_run(fn, *args)

    store.run = failing_run
    channel = await run_summary(store)
    assert channel.broadcast.call_count == 4  # still sent, and only once
    assert "Failed to load daily summary state" in caplog.text
    assert "Failed to save daily summary state" in caplog.text


@pytest.mark.parametrize("broken, teams, phones, logged", [
    ("compute_summary", 0, 0, "Failed to send the daily summary\n"),
    ("daily_summary", 0, 1, "Failed to send the daily summary\n"),
    ("combined_daily_summary", 3, 0, "Failed to send the daily summary to phones\n"),
])
async def test_daily_summary_loop_survives_a_failing_summary(store, caplog, broken, teams, phones, logged):
    """An unexpected error skips only what it broke that day, logged, without ending the loop."""
    with patch(f"isis_monitor.summary.{broken}", side_effect=RuntimeError("boom")):
        channel = await run_summary(store)
    assert (len(sent(channel, teams=True)), len(sent(channel, teams=False))) == (teams, phones)
    assert caplog.text.count("Failed to send") == caplog.text.count(logged) == 1  # not retried every tick


async def test_daily_summary_tells_teams_nothing_of_diamond(store):
    state = DaemonState(beams=(*DEFAULT_BEAMS, DIAMOND_BEAM))
    state.history["Diamond"].append((noon() - timedelta(hours=1), 300.0, "high"))
    channel = await run_summary(store, state, now=noon(), sample_interval=86400.0)
    assert [n.beam for n in sent(channel, teams=True)] == ["TS1", "TS2", "Muons"]
    (phones,) = sent(channel, teams=False)
    assert phones.text.splitlines() == [
        "⚪ ISIS  🟢 Diamond", "TS1: no data", "TS2: no data", "Muons: no data", "Diamond: 100% up, 0 trips"]


async def test_daily_summary_is_a_card_per_beam_in_teams_and_one_push(store):
    config = AppConfig(beam_teams_url="http://beam", push_url="http://push", push_secret=SECRET)
    beam_channel, *_ = build_channels(config, dummy=False)
    with patch.object(Notifier, "queue", autospec=True) as queue:
        await run_summary(store, channel=beam_channel)
    assert [(type(c.args[0]), c.args[2]) for c in queue.call_args_list] == [
        (TeamsNotifier, "TS1"), (TeamsNotifier, "TS2"), (TeamsNotifier, "Muons"), (WebhookNotifier, "")]
