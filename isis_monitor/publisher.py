"""Sends the daemon's status to the push site, and announces when the site stops taking it."""
import asyncio
import logging
import math
import time
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional, Tuple

import aiohttp

from isis_monitor.daemon_state import DaemonState
from isis_monitor.messages import (
    NO_ANSWER,
    UNREACHABLE,
    Notification,
    push_site_back,
    push_site_down,
)
from isis_monitor.notifiers import signed_json

logger = logging.getLogger(__name__)


def _taken(code: int) -> bool:
    return 200 <= code < 300  # the push site gives 204; another receiver may not


class OutageWatch:
    """Announces that the push site is down, and that it's back.

    It's down after DOWN_AFTER seconds since the first status it didn't take,
    with none taken in the last STEADY seconds, and back once it has taken
    them for STEADY seconds without a failure. Fewer change nothing, so a site
    that comes and goes neither restarts the count nor sends a string of
    cards, and one that still takes most of them isn't called down. Both are
    judged as a status is sent, so later with a long status_interval.

    What was announced is in `state`, so a restart of the daemon neither
    repeats it nor loses the all-clear; an outage not yet announced is counted
    afresh. `announce` sends the notification and saves the state.
    """
    DOWN_AFTER = 300.0
    STEADY = 60.0

    def __init__(self, state: DaemonState, announce: Callable[[Notification], Awaitable[None]]):
        self._state, self._announce = state, announce
        # The first failure, and the first status taken since the last one, each by time.monotonic() and the clock
        self._failing: Optional[Tuple[float, datetime]] = None
        self._taking: Optional[Tuple[float, datetime]] = None
        self._taken_at = -math.inf

    async def result(self, code: int, now: float) -> None:
        """Note the site's reply to a status sent at `now` (time.monotonic())."""
        time_now = datetime.now(timezone.utc)
        steady = self._taking is not None and now - self._taking[0] >= self.STEADY
        since = self._state.push_down_since
        if _taken(code) or code == 409:  # 409: up, but its last status is newer
            self._taking, self._taken_at = self._taking or (now, time_now), now
            if steady and since:
                self._state.push_down_since = None
                await self._announce(push_site_back(since=since, until=self._taking[1], time_now=time_now))
            return
        if self._failing is None or steady:
            self._failing = now, time_now
        self._taking = None
        if not since and now - self._failing[0] >= self.DOWN_AFTER and now - self._taken_at >= self.STEADY:
            self._state.push_down_since = self._failing[1]
            await self._announce(push_site_down(code, since=self._failing[1], time_now=time_now))


class StatusPublisher:
    """POSTs the status to the push site (`url` + "/status", e.g.
    .../ingest/status): every `interval` seconds if it has changed, and at
    least every HEARTBEAT, so the site can tell the monitor is up. Nothing
    queues: each send is the latest status, and one the site didn't take is
    sent again next time."""
    HEARTBEAT = 30.0
    UNHEARD = 3  # of the status's interval_s without the site taking one: as long as the site shows it offline

    def __init__(self, url: str, secret: bytes, build: Callable[[], dict], interval: float,
                 session: aiohttp.ClientSession, timeout: float = 2.0, where: str = "",
                 watch: Optional[OutageWatch] = None):
        """`where` names the site in the log, if not `url` (e.g. a Unix socket's path);
        `watch` is told how each send went."""
        self.url = url.rstrip("/") + "/status"
        self.where = where or self.url
        self.secret, self.build, self.interval = secret, build, interval
        self.session, self.timeout, self.watch = session, timeout, watch
        self._sent: Optional[dict] = None  # the last status the site took, but for generated_at
        self._sent_at = -math.inf  # when, by time.monotonic()
        self._taken_at: Optional[float] = None  # when the site last took one, or publishing began
        self._warned: Optional[int] = None  # the code last warned of, NO_ANSWER for any that may pass

    async def run(self) -> None:
        while True:
            await self.publish(time.monotonic())
            await asyncio.sleep(self.interval)

    async def publish(self, now: float) -> None:
        """Send the status if it has changed, or the last was HEARTBEAT ago;
        warn once if the site hasn't taken one for UNHEARD of its interval_s."""
        try:
            status = self.build()
        except Exception:  # a bug: logged, and the next try builds it again
            logger.exception("Failed to build the status")
            return
        content = {k: v for k, v in status.items() if k != "generated_at"}
        if content == self._sent and now - self._sent_at < self.HEARTBEAT:
            return
        code = await self._send(status)
        if _taken(code) or code == 409:  # 409: no newer than its last, so not worth re-sending
            self._sent, self._sent_at = content, now
        self._log(code, now, status.get("interval_s", self.HEARTBEAT))
        if self.watch:
            try:
                await self.watch.result(code, now)
            except Exception:  # a bug: logged, and the status still goes out
                logger.exception("Failed to watch for a push site outage")

    def _log(self, code: int, now: float, interval_s: float) -> None:
        """Warn once when the site stops taking the status, and say when it takes it
        again. A refusal (e.g. 400 for one it can't read, 401 for a wrong secret,
        404 for an older site) or no connection is warned of at once; what may
        pass (no answer, a 5xx while it's busy, or a 409 after a clock step) once
        it has lasted UNHEARD of the status's interval_s. A 409 ends a refusal."""
        if self._taken_at is None:
            self._taken_at = now
        if _taken(code) or (code == 409 and self._warned not in (None, NO_ANSWER)):
            if self._warned is not None:
                logger.info("Push site takes the status again")
            self._taken_at, self._warned = now, None
        elif code == UNREACHABLE or (300 <= code < 500 and code != 409):
            if code != self._warned:
                problem = (f"Can't reach the push site at {self.where} to send the status" if code == UNREACHABLE
                           else f"Push site refuses the status: HTTP {code}")
                logger.warning(f"{problem}; its Status page won't update")
            self._warned = code
        elif self._warned is None and now - self._taken_at >= self.UNHEARD * interval_s:
            logger.warning(f"Push site at {self.where} hasn't taken the status for {now - self._taken_at:.0f}s; "
                           "its Status page shows the monitor offline")
            self._warned = NO_ANSWER

    async def _send(self, status: dict) -> int:
        """The site's HTTP status, or UNREACHABLE or NO_ANSWER; any failure is
        only logged, and never stops the publisher."""
        try:
            async with self.session.post(
                self.url, timeout=aiohttp.ClientTimeout(total=self.timeout), allow_redirects=False,
                **signed_json(status, self.secret),
            ) as resp:
                logger.debug(f"Push site's reply to the status: HTTP {resp.status}")
                return resp.status
        except (aiohttp.ClientError, TimeoutError) as exc:
            logger.debug(f"Failed to send the status: {exc!r}")
            if isinstance(exc, aiohttp.ClientConnectorError):  # not a slow or dropped send, which may pass
                return UNREACHABLE
        except Exception:  # a bug: logged, and the next send tries again
            logger.exception("Failed to send the status")
        return NO_ANSWER
