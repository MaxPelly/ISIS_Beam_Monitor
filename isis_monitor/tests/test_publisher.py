import asyncio
import contextlib
import itertools
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from isis_monitor.daemon_state import DaemonState
from isis_monitor.messages import NO_ANSWER, UNREACHABLE
from isis_monitor.publisher import OutageWatch, StatusPublisher
from isis_monitor.tests.helpers import SECRET, receiver, wait_until

NOW = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)
T = 1000.0  # time.monotonic() is far from 0


# ---------------------------------------------------------------------------
# StatusPublisher
# ---------------------------------------------------------------------------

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
    for status in (204, 400, 400, 400, 409, 204, 409, 503, 204, 401, 503, 401, 401):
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


@pytest.mark.parametrize("replies, interval_s, warned_at, again", [
    # Timeouts (0, none), 5xx and 409s (e.g. after a clock step) pass until the site would show the monitor offline.
    ([204, 503, 0, 409, 503, 204], 30, 90, 1),
    ([204, 204, 503, 503, 503, 204], 30, 120, 1),  # 90s from the last it took
    ([503, 503, 503, 503, 204], 30, 90, 1),  # or from the first try
    ([204, 503, 503, 503, 503, 503, 204], 45, 150, 1),  # as the site judges, by its interval_s
    ([204, 401, 401, 401, 401, 204], 30, None, 1),  # a refusal is warned of as such
    ([204, 503, 503, 503, 401, 204], 30, 90, 1),  # and says when it's over, once
    ([204, 401, 401, 401, 409, 503], 30, None, 1),  # even with a 409: not "not taken" at once
    ([204, 503, 503, 503, 409], 30, 90, 0),  # which a 409 doesn't end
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
    with patch("isis_monitor.publisher.datetime") as clock:
        for at, code in every(5, 0, 345, 0) + every(5, 345, 410, 204):
            clock.now.return_value = NOW + timedelta(seconds=at)
            await watch.result(code, T + at)
            if at == 340:
                assert state.push_down_since == NOW
    down, back = cards
    assert (down.timestamp, down.facts) == (NOW + timedelta(seconds=300), [("Since", "Tue 13 Oct 13:00")])
    assert back.timestamp == NOW + timedelta(seconds=405)
    assert back.facts == [("Down since", "Tue 13 Oct 13:00"), ("Down for", "5m")]  # 5m 45s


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
