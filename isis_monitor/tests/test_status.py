import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from isis_monitor.config import InstrumentConfig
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
    assert [b["name"] for b in status["beams"]] == ["TS1", "TS2", "Muons"]
    assert status["mcr"]["news"] == "Beam on." and status["mcr"]["seen_at"]
    assert status["health"]["beam"] == "connected"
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


# ---------------------------------------------------------------------------
# StatusPublisher
# ---------------------------------------------------------------------------

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import hashlib  # noqa: E402
import hmac  # noqa: E402
import itertools  # noqa: E402
from unittest.mock import AsyncMock, MagicMock, patch  # noqa: E402

import aiohttp  # noqa: E402
import pytest  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402

from isis_monitor.status import NO_ANSWER, UNREACHABLE, OutageWatch, StatusPublisher  # noqa: E402
from isis_monitor.tests.helpers import wait_until  # noqa: E402

SECRET = b"s" * 32


@contextlib.asynccontextmanager
async def receiver(status=204):
    """A push site stand-in recording each verified status it's sent."""
    received = []

    async def ingest_status(request):
        body = await request.read()
        signed = request.headers["X-Timestamp"].encode() + b"." + body
        assert request.headers["X-Signature"] == hmac.new(SECRET, signed, hashlib.sha256).hexdigest()
        received.append(json.loads(body))
        return web.Response(status=status)
    app = web.Application()
    app.router.add_post("/ingest/status", ingest_status)
    async with TestServer(app) as server:
        server.received = received
        yield server


@contextlib.asynccontextmanager
async def publishing(url, interval=0.02, build=lambda: {"n": 1}, heartbeat=0.05):
    async with aiohttp.ClientSession() as session:
        publisher = StatusPublisher(url, SECRET, build, interval, session, timeout=1)
        with patch.object(StatusPublisher, "HEARTBEAT", heartbeat):
            task = asyncio.create_task(publisher.run())
            try:
                yield publisher
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


async def test_the_status_is_sent_signed_at_start_and_every_heartbeat():
    """To <ingest URL>/status (the receiver serves only that), as is the next test's with a trailing slash."""
    async with receiver() as server:
        async with publishing(str(server.make_url("/ingest"))):  # the same status each time
            await wait_until(lambda: len(server.received) >= 3)
    assert server.received[0] == {"n": 1}


async def test_a_status_is_sent_only_when_it_changes_or_the_heartbeat_is_due():
    content = {"n": 1}
    async with receiver() as server, aiohttp.ClientSession() as session:
        publisher = StatusPublisher(str(server.make_url("/ingest/")), SECRET, lambda: {**content, "generated_at": "now"},
                                    5, session)
        for now, n in ((0, 1), (5, 1), (10, 2), (15, 2), (20, 2), (40, 2)):  # HEARTBEAT is 30s
            content["n"] = n
            await publisher.publish(now)
    assert [(r["n"]) for r in server.received] == [1, 2, 2]  # at 0, on the change at 10, and the heartbeat at 40


async def test_a_receiver_that_is_down_or_refuses_doesnt_stop_publishing(caplog):
    caplog.set_level("DEBUG")
    async with publishing("http://127.0.0.1:9/ingest"):
        await wait_until(lambda: caplog.text.count("Failed to send the status") >= 2)
    async with receiver(status=404) as server:  # an older push site, without /ingest/status
        async with publishing(str(server.make_url("/ingest"))):  # refused, so sent again each time
            await wait_until(lambda: len(server.received) >= 2)
    assert caplog.text.count("Push site refuses the status: HTTP 404") == 1  # once, not every send
    assert caplog.text.count("Can't reach the push site at http://127.0.0.1:9/ingest/status") == 1


def test_refusals_are_warned_of_once_and_recovery_noted(caplog):
    caplog.set_level("INFO")
    publisher = StatusPublisher("http://x/ingest", SECRET, dict, 60, MagicMock())
    assert publisher.url == StatusPublisher("http://x/ingest/", SECRET, dict, 60, MagicMock()).url == "http://x/ingest/status"
    for status in (204, 400, 400, 409, 204, 409, 503, 204, 401, 503, 401):
        publisher._log(status, 0, 30)
    assert caplog.text.count("refuses the status: HTTP 400") == 1
    assert caplog.text.count("refuses the status: HTTP 401") == 1  # a busy site in between isn't a recovery
    assert caplog.text.count("takes the status again") == 1
    assert "503" not in caplog.text  # passing, so only at debug


async def test_a_failing_build_is_logged_and_retried_and_a_lone_surrogate_sent_as_a_question_mark(caplog):
    build = MagicMock(side_effect=itertools.chain([RuntimeError("bug")], itertools.repeat({"t": "\ud800"})))
    async with receiver() as server:
        async with publishing(str(server.make_url("/ingest")), build=build):
            await wait_until(lambda: server.received)
    assert "Failed to build the status" in caplog.text
    assert server.received[0] == {"t": "?"}


def test_every_string_fits_the_push_sites_limits():
    """A longer one would make the site refuse the whole status."""
    long = "x" * 2000
    pearl = in_run(tracker("P" * 40), long + "\ud800", number=long, state=long)
    pearl.runs.rb, pearl.beam_target = long, long
    state = state_with(pearl)
    state.mcr_news = long
    status = build(state, {}, 60, NOW)
    (inst,) = status["instruments"]
    assert (len(inst["name"]), len(inst["beam"]), len(inst["run_number"]), len(inst["run_state"]),
            len(inst["rb"]), len(inst["title"]), len(status["mcr"]["news"])) == (32, 16, 32, 32, 32, 200, 1000)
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


T = 1000.0  # time.monotonic() is far from 0


@pytest.mark.parametrize("replies, interval_s, warned_at, again", [
    # Timeouts (0, none), 5xx and 409s (e.g. after a clock step) pass until the site would show the monitor offline.
    ([204, 503, 0, 409, 503, 204], 30, 90, 1),
    ([204, 204, 503, 503, 503, 204], 30, 120, 1),  # 90s from the last it took
    ([503, 503, 503, 503, 204], 30, 90, 1),  # or from the first try
    ([204, 503, 503, 503, 503, 503, 204], 45, 150, 1),  # as the site judges, by its interval_s
    ([204, 401, 401, 401, 401, 204], 30, None, 1),  # a refusal is warned of as such
    ([204, 503, 503, 503, 401, 204], 30, 90, 1),  # and says when it's over, once
    ([204, 401, 401, 401, 409, 503], 30, None, 1),  # even with a 409: not "not taken" at once
])
async def test_a_site_that_keeps_not_taking_the_status_is_warned_of_once(caplog, replies, interval_s, warned_at, again):
    caplog.set_level("INFO")
    publisher = StatusPublisher("http://x/ingest", SECRET, lambda: {"interval_s": interval_s}, 5, MagicMock())

    async def send(status):
        return replies[int(now - T) // 30] or NO_ANSWER

    with patch.object(publisher, "_send", send):
        for now in range(int(T), int(T) + 30 * len(replies), 30):  # every heartbeat, the status being unchanged
            await publisher.publish(now)
            warned = warned_at is not None and now - T >= warned_at
            assert ("hasn't taken the status" in caplog.text) is warned, now - T
    assert caplog.text.count("hasn't taken the status") == (warned_at is not None)
    assert caplog.text.count("takes the status again") == again


@pytest.mark.parametrize("code", [200, 204, 409])  # 200 from another receiver than the push site
async def test_a_status_taken_isnt_sent_again_before_the_heartbeat_nor_warned_of(caplog, code):
    caplog.set_level("INFO")
    publisher = StatusPublisher("http://x/ingest", SECRET, lambda: {"n": 1}, 5, MagicMock())
    with patch.object(publisher, "_send", AsyncMock(return_value=code)) as send:
        for now in (T, T + 5, T + 10):
            await publisher.publish(now)
    assert send.await_count == 1 and not caplog.records


async def test_a_slow_site_isnt_reported_unreachable(caplog):
    """A timeout may pass; only a site that can't be connected to is warned of."""
    caplog.set_level("DEBUG")
    publisher = StatusPublisher("http://x/ingest", SECRET, dict, 60, MagicMock())
    publisher.session.post.side_effect = TimeoutError
    assert await publisher._send({"n": 1}) == NO_ANSWER
    assert "Failed to send the status" in caplog.text and "Can't reach" not in caplog.text


# ---------------------------------------------------------------------------
# OutageWatch
# ---------------------------------------------------------------------------

def watch_of(state=None):
    """An OutageWatch, and the list of cards it sends."""
    cards = []

    async def announce(notification):
        cards.append(notification)
    return OutageWatch(state or DaemonState(), announce), cards


async def replay(watch, cards, replies):
    """Give `watch` each (seconds, reply); the (seconds, title) of each card."""
    sent = []
    for at, code in replies:
        await watch.result(code, T + at)
        sent += [(at, card.title) for card in cards]
        cards.clear()
    return sent


def every(step, start, end, code):
    return [(at, code) for at in range(start, end, step)]


DOWN, BACK = "Push site down", "Push site back"


@pytest.mark.parametrize("replies, sent", [
    pytest.param(every(5, 0, 300, 0) + every(30, 300, 420, 204), [], id="under 5 minutes"),
    pytest.param(every(5, 0, 900, 0) + every(30, 900, 1200, 204), [(300, DOWN), (960, BACK)], id="one card each"),
    pytest.param([(0, 204), (30, 0), *every(5, 35, 340, -1)], [(330, DOWN)], id="from the first failure, not the last success"),
    pytest.param([(0, 503), (100, 0), (200, 401), (300, -1)], [(300, DOWN)], id="whatever the reasons"),
    pytest.param(every(30, 0, 3600, 409), [], id="409 is up"),
    pytest.param(every(30, 0, 3600, 200), [], id="so is another receiver's 200"),
    pytest.param(every(5, 0, 200, 0) + [(200, 204)] + every(5, 205, 400, 0), [(300, DOWN)], id="a brief success doesn't restart the count"),
    pytest.param(every(5, 0, 290, 0) + [(290, 204)] + every(5, 295, 400, 0), [(350, DOWN)], id="nor is it called down just after one"),
    pytest.param(every(5, 0, 290, 0) + every(30, 290, 380, 204) + every(5, 380, 600, 0), [], id="a minute's does"),
    pytest.param([(at, 0 if at % 60 < 30 else 204) for at in range(0, 3600, 5)], [], id="up half the time"),
    pytest.param(every(5, 0, 300, 0) + [(at, 0 if at % 60 < 10 else 204) for at in range(300, 3600, 5)], [(300, DOWN)],
                 id="up and down again within a minute: no more cards"),
    # A status_interval of an hour: one failure is only that, and a success ends it.
    pytest.param([(0, 204), (3600, 0), (7200, 204), (10800, 0), (14400, 204)], [], id="hourly, single failures"),
    pytest.param([(0, 204), (3600, 0), (7200, 0), (10800, 204), (14400, 204)], [(7200, DOWN), (14400, BACK)], id="hourly, down"),
])
async def test_an_outage_is_announced_once_and_so_is_its_end(replies, sent):
    assert await replay(*watch_of(), replies) == sent


async def test_a_restart_neither_repeats_an_outage_nor_loses_the_all_clear():
    state = DaemonState()
    watch, cards = watch_of(state)
    await replay(watch, cards, every(5, 0, 305, 0))
    since = state.push_down_since
    assert since

    restored = DaemonState()
    restored.restore_from_snapshot_json(json.dumps(state.snapshot()))
    assert restored.push_down_since == since
    watch, cards = watch_of(restored)
    assert await replay(watch, cards, every(5, 0, 900, 0) + every(30, 900, 990, 204)) == [(960, BACK)]
    assert restored.push_down_since is None
    # The next outage is a new one.
    assert await replay(watch, cards, every(5, 990, 1300, 0)) == [(1290, DOWN)]


async def test_the_cards_give_the_first_failure_and_the_first_success_not_when_they_were_sent():
    state = DaemonState()
    watch, cards = watch_of(state)
    with patch("isis_monitor.status.datetime") as clock:
        for at, code in every(5, 0, 345, 0) + every(5, 345, 410, 204):
            clock.now.return_value = NOW + timedelta(seconds=at)
            await watch.result(code, T + at)
            if at == 340:
                assert state.push_down_since == NOW
    down, back = cards
    assert (down.timestamp, down.facts) == (NOW + timedelta(seconds=300), [("Since", "Tue 13 Oct 13:00")])
    assert back.timestamp == NOW + timedelta(seconds=405)
    assert back.facts == [("Down since", "Tue 13 Oct 13:00"), ("Down for", "5m")]  # 5m 45s


@pytest.mark.parametrize("code, phones, why", [
    (UNREACHABLE, "Phones aren't", "can't be reached"),
    (NO_ANSWER, "Phones aren't", "isn't answering"),
    (503, "Phones aren't", "is failing (HTTP 503)"),
    (401, "Phones aren't", "refuses the monitor's signature (HTTP 401)"),
    (404, "Phones may not be", "doesn't have the address the monitor sends to (HTTP 404)"),
    (400, "Phones may not be", "refuses the monitor's status (HTTP 400)"),  # it may still take notifications
])
async def test_the_outage_card_says_why(code, phones, why):
    watch, cards = watch_of()
    for at in (0, 300):
        await watch.result(code, T + at)
    (card,) = cards
    assert card.text.startswith(f"{phones} getting notifications: the push site {why}")
    assert card.text.endswith(". Teams still is.")
    assert [name for name, _ in card.facts] == ["Since"]


async def test_the_publisher_tells_the_watch_how_each_send_went():
    watch = MagicMock(result=AsyncMock())
    publisher = StatusPublisher("http://127.0.0.1:9/ingest", SECRET, lambda: {"n": 1}, 5, MagicMock(), watch=watch)
    async with aiohttp.ClientSession() as session:
        publisher.session = session
        await publisher.publish(T)
        with patch.object(session, "post", side_effect=aiohttp.ServerDisconnectedError):
            await publisher.publish(T + 5)
        async with receiver() as server:
            publisher.url = str(server.make_url("/ingest/status"))
            await publisher.publish(T + 10)
            await publisher.publish(T + 15)  # unchanged, so not sent
    assert [c.args for c in watch.result.await_args_list] == [(UNREACHABLE, T), (NO_ANSWER, T + 5), (204, T + 10)]


async def test_a_failing_watch_is_logged_and_doesnt_stop_publishing(caplog):
    watch = MagicMock(result=AsyncMock(side_effect=RuntimeError("bug")))
    publisher = StatusPublisher("http://x/ingest", SECRET, lambda: {"n": 1}, 5, MagicMock(), watch=watch)
    with patch.object(publisher, "_send", AsyncMock(return_value=503)) as send:
        for now in (T, T + 5):
            await publisher.publish(now)
    assert send.await_count == 2 and caplog.text.count("Failed to watch for a push site outage") == 2
