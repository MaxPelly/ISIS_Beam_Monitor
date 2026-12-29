"""The status the daemon publishes to the push site's status page.

build() is a pure function of the daemon's state; see the push site's
status.py for the payload's layout (version 1). Beams and instruments with
no live reading are sent as unknown, never as zero, so a feed outage doesn't
look like the beam going off.
"""
import asyncio
import logging
import math
import re
import time
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from typing import Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

import aiohttp

from isis_monitor import __version__
from isis_monitor.config import BEAM_NAMES
from isis_monitor.daemon_state import HISTORY_WINDOW, MCR_NEWS_PLACEHOLDER, DaemonState
from isis_monitor.messages import (
    Notification,
    get_timezone,
    push_site_back,
    push_site_down,
    sparkline_chars,
)
from isis_monitor.notifiers import signed_json

logger = logging.getLogger(__name__)

HISTORY = HISTORY_WINDOW  # all the daemon keeps
HISTORY_POINTS = 144  # 10-minute bins
# The push site's limits (its status.py); anything longer would make it refuse the whole status.
SHORT, LABEL, MAX_TITLE, MAX_NEWS = 16, 32, 200, 1000
MAX_INSTRUMENTS = 64  # the push site refuses a status with more


def _text(value: object, limit: int) -> str:
    """Text the site will take: at most `limit` characters, and valid UTF-8
    (PVWS can deliver lone surrogates, which become "?")."""
    return str(value).encode("utf-8", "replace").decode("utf-8")[:limit]


def _number(value: object) -> Optional[float]:
    return round(value, 2) if isinstance(value, (int, float)) and math.isfinite(value) else None


def _iso(ts: Optional[datetime]) -> Optional[str]:
    return ts.astimezone(timezone.utc).isoformat(timespec="seconds") if ts else None


def _history(samples, now: datetime) -> dict:
    """The last 24h of (time, current, power) samples (oldest first), as each
    10-minute bin's mean current and its most common power; [None, "unknown"]
    where there are none. Bins are on fixed 10-minute boundaries, the last one
    still filling, so they don't shift from one status to the next."""
    width = HISTORY / HISTORY_POINTS
    end = datetime.fromtimestamp((now.timestamp() // width.total_seconds() + 1) * width.total_seconds(), timezone.utc)
    start = end - HISTORY
    bins = [[] for _ in range(HISTORY_POINTS)]
    for ts, current, power in reversed(samples):  # newest first, so it can stop at 24h
        if ts < start:
            break
        bins[min(int((ts - start) / width), HISTORY_POINTS - 1)].append((current, power))
    values = [
        [_number(sum(c for c, _ in b) / len(b)), _text(Counter(p for _, p in b).most_common(1)[0][0], SHORT)] if b
        else [None, "unknown"]
        for b in bins
    ]
    return {"interval_s": width.total_seconds(), "values": values}


def _instrument(name: str, view: dict) -> dict:
    run_state = view.get("run_state", "")
    counts = view.get("counts")
    started = view.get("run_started_at")
    return {
        "name": _text(name, LABEL),
        "beam": _text(view.get("beam_target", ""), SHORT),
        "run_number": _text(view.get("run_number", ""), LABEL),
        "run_state": _text(run_state, LABEL),
        "title": _text(view.get("run_name", ""), MAX_TITLE),
        "started_at": _iso(datetime.fromisoformat(started)) if started else None,
        # Unknown while the DAE's state is (e.g. its IOC or the gateway is down), not the last value.
        "counts": _number(counts) if run_state and counts is not None and counts >= 0 else None,
        "target": _number(view.get("target")),
        "auto": bool(view.get("auto")),
        "rb": _text(view.get("rb_number", ""), LABEL),
    }


def build(state: DaemonState, since: Dict[str, Optional[datetime]], interval_s: float,
          now: Optional[datetime] = None) -> dict:
    """The status now. `since` is when each beam's power last changed."""
    now = now or datetime.now(timezone.utc)
    beams = []
    for name in BEAM_NAMES:
        beam = state.beam_states[name]
        known = beam["power"] != "unknown"
        beams.append({
            "name": name,
            "current": _number(float(beam["current"])) if known else None,
            "power": _text(beam["power"], SHORT),
            "since": _iso(since.get(name)) if known else None,
            "history": _history(state.history[name], now),
        })
    news = "" if state.mcr_news == MCR_NEWS_PLACEHOLDER else state.mcr_news
    return {
        # To the millisecond: the site only keeps a status newer than the last.
        "v": 1, "kind": "status", "generated_at": now.astimezone(timezone.utc).isoformat(timespec="milliseconds"),
        "interval_s": interval_s,
        "monitor_version": _text(__version__, LABEL),
        "health": {_text(k, SHORT): _text(v, SHORT) for k, v in state.health.items()},
        "beams": beams,
        "instruments": [_instrument(name, view) for name, view in state.instruments().items()][:MAX_INSTRUMENTS],
        "mcr": {"news": _text(news, MAX_NEWS), "seen_at": _iso(state.mcr_news_at)},
    }


UNREACHABLE, NO_ANSWER = 0, -1  # in place of an HTTP status: no connection, or no reply over one


def _down_reason(code: int) -> Tuple[str, str]:
    """How the site is failing, in plain words, and whether phones are getting
    notifications: they are signed and sent as the status is, but a site that
    refuses only the status may take them."""
    arent, may_not = "Phones aren't", "Phones may not be"
    if code == UNREACHABLE:
        return "the push site can't be reached", arent
    if code == NO_ANSWER:
        return "the push site isn't answering", arent
    if code >= 500:
        return f"the push site is failing (HTTP {code})", arent
    if code == 401:
        return "the push site refuses the monitor's signature (HTTP 401), e.g. for a wrong secret or clock", arent
    if code == 404:
        return "the push site doesn't have the address the monitor sends to (HTTP 404)", may_not
    return f"the push site refuses the monitor's status (HTTP {code})", may_not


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
        if 200 <= code < 300 or code == 409:  # 409: up, but its last status is newer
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
            reason, phones = _down_reason(code)
            await self._announce(push_site_down(reason, phones=phones, since=self._failing[1], time_now=time_now))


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
        self._refused: Optional[int] = None  # the HTTP status the site last refused one with, 0 if unreachable
        self._sent: Optional[dict] = None  # the last status the site took, but for generated_at
        self._sent_at = -math.inf  # when, by time.monotonic()
        # When the site last took one (204), or publishing began or a refusal ended; None until then
        self._taken_at: Optional[float] = None
        self._unheard = False  # whether it's been warned that the site isn't taking them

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
        if code in (204, 409):  # 409: no newer than its last, so not worth re-sending
            self._sent, self._sent_at = content, now
        if code == 204:
            if self._unheard:
                logger.info("Push site takes the status again")
            self._taken_at, self._unheard = now, False
        elif self._taken_at is None:
            self._taken_at = now
        elif (not self._unheard and self._refused is None
              and now - self._taken_at >= self.UNHEARD * status.get("interval_s", self.HEARTBEAT)):
            # E.g. timing out, busy (5xx) or 409 after a clock step: a refusal is warned of in _took.
            logger.warning(f"Push site at {self.where} hasn't taken the status for {now - self._taken_at:.0f}s; "
                           "its Status page shows the monitor offline")
            self._unheard = True
        if self.watch:
            try:
                await self.watch.result(code, now)
            except Exception:  # a bug: logged, and the status still goes out
                logger.exception("Failed to watch for a push site outage")

    def _took(self, status: int) -> None:
        """Warns once when the site starts refusing the status (e.g. 400 for one it
        can't read, 401 for a wrong secret, 404 for an older site) or can't be
        reached (status 0, e.g. its socket missing or not this user's to use),
        and when it takes it again; 409 (not newer than the last, e.g. after a
        clock step) is routine, and a 5xx (e.g. 503 while an admin command holds
        its database) passes."""
        if status >= 500:
            logger.debug(f"Push site didn't take the status: HTTP {status}")
            return
        refused = None if status in (204, 409) else status
        if refused != self._refused:
            self._unheard, self._taken_at = False, None  # this says why, and when it's over
            if refused == 0:
                logger.warning(f"Can't reach the push site at {self.where} to send the status; its Status page won't update")
            elif refused:
                logger.warning(f"Push site refuses the status: HTTP {status}; its Status page won't update")
            else:
                logger.info("Push site takes the status again")
        self._refused = refused
        if status == 409:
            logger.debug("Push site didn't take the status: HTTP 409 (not newer than the last)")

    async def _send(self, status: dict) -> int:
        """The site's HTTP status, or UNREACHABLE or NO_ANSWER; any failure is
        only logged, and never stops the publisher."""
        try:
            async with self.session.post(
                self.url, timeout=aiohttp.ClientTimeout(total=self.timeout), allow_redirects=False,
                **signed_json(status, self.secret),
            ) as resp:
                self._took(resp.status)
                return resp.status
        except (aiohttp.ClientError, TimeoutError) as exc:
            logger.debug(f"Failed to send the status: {exc!r}")
            if isinstance(exc, aiohttp.ClientConnectorError):  # not a slow or dropped send, which may pass
                self._took(UNREACHABLE)
                return UNREACHABLE
        except Exception:  # a bug: logged, and the next send tries again
            logger.exception("Failed to send the status")
        return NO_ANSWER


SPARK_BINS = 3  # 10-minute bins per sparkline character: 48 characters for 24h
TITLE_WIDTH = 40


def _cells(text: str) -> int:
    """The terminal columns `text` takes: two for a wide character (e.g. an emoji), none for a combining one."""
    return sum(0 if unicodedata.category(c) in ("Mn", "Me", "Cf") else
               2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _cut(text: str, width: int) -> str:
    if _cells(text) <= width:
        return text
    while text and _cells(text) >= width:
        text = text[:-1]
    return text + "…"


def _flow(pieces: Iterable[str], width: int, sep: str = " ") -> List[str]:
    """The non-empty `pieces` on as few lines of `width` columns as they fit, none of them split
    (so one that is wider, e.g. a URL, is left to the terminal to wrap)."""
    lines = []
    for piece in filter(None, pieces):
        if lines and _cells(lines[-1] + sep + piece) <= width:
            lines[-1] += sep + piece
        else:
            lines.append(piece)
    return lines


def _spark(values: List[Optional[float]], width: int) -> str:
    """A beam's history in at most `width` characters, or "" if there's none."""
    size = max(SPARK_BINS, math.ceil(len(values) / width))
    groups = [values[i:i + size] for i in range(0, len(values), size)]
    means = [None if not (known := [v for v in g if v is not None]) else sum(known) / len(known) for g in groups]
    floor = min((m for m in means if m is not None), default=0.0)  # gaps mustn't stretch the scale
    chars = sparkline_chars([floor if m is None else m for m in means], len(means))
    spark = "".join("·" if m is None else "_" if c == " " else c for m, c in zip(means, chars, strict=True))  # _ is zero
    return spark if spark.strip("·") else ""  # nothing for 24h


def render_text(status: dict, columns: int = 0) -> str:
    """The status as plain text for a terminal, times in the configured timezone:
    a line per beam and instrument or, if those don't fit in `columns` (0 if
    unknown), several short ones."""
    def local(text: Optional[str], fmt: str = "%H:%M") -> str:
        return datetime.fromisoformat(text).astimezone(get_timezone()).strftime(fmt) if text else "?"

    def number(value: Optional[float], digits: int = 1) -> str:
        return "?" if value is None else f"{value:.{digits}f}"

    head = [f"ISIS Beam Monitor v{status['monitor_version']}", f"at {local(status['generated_at'], '%a %d %b %H:%M:%S')}"]
    health = "(" + ", ".join(f"{k} {v}" for k, v in status["health"].items()) + ")"
    beams = [(b["name"], number(b["current"]), b["power"], f"since {local(b['since'])}" if b["since"] else "",
              [v for v, _ in b["history"]["values"]]) for b in status["beams"]]
    instruments = []
    for inst in status["instruments"]:
        target = "" if inst["target"] is None else f"/{'≈' if inst['auto'] else ''}{inst['target']:.0f}"
        title = inst["title"] if len(inst["title"]) <= TITLE_WIDTH else inst["title"][:TITLE_WIDTH - 1] + "…"
        instruments.append((inst["name"], inst["beam"], inst["run_number"] or "-", inst["run_state"] or "?",
                            number(inst["counts"]) + target, title))
    seen = f" (since {local(status['mcr']['seen_at'], '%a %d %b %H:%M')})" if status["mcr"]["seen_at"] else ""
    news_head, news = f"MCR news{seen}:", status["mcr"]["news"] or "(none yet)"

    lines = [f"{' '.join(head)} {health}", ""]
    for name, current, power, since, values in beams:
        lines.append(f"{name:<6}{current:>7} µA  {power:<8}{since:<13}{_spark(values, len(values) or 1)}".rstrip())
    width = max([12] + [len(name) + 2 for name, *_ in instruments])
    lines += ["", f"{'Instrument':<{width}}{'Beam':<6}{'Run':<10}{'State':<11}{'µA·h':>13}  Title"]
    for name, beam, run, state, counts, title in instruments:
        lines.append(f"{name:<{width}}{beam:<6}{run:<10}{state:<11}{counts:>13}  {title}".rstrip())
    lines += ["", news_head]
    if not columns or max(map(_cells, lines)) <= columns:  # the news is free text, so has no say
        return "\n".join([*lines, news])

    inner = columns - 2  # less the indent under an instrument's name
    lines = _flow(head, columns) + _flow(re.split("(?<=,) ", health), columns) + [""]
    for name, current, power, since, values in beams:
        lines += _flow([f"{name:<5} {current:>5} µA", f"{power:<7}", since], columns)
        lines += [_spark(values, columns)] if any(v is not None for v in values) else []
    for name, beam, run, state, counts, title in instruments:
        lines += ["", "\n  ".join([*_flow([name, beam, f"run {run}", "state ?" if state == "?" else state], inner, "  "),
                                   f"{counts} µA·h",
                                   *_flow([_cut(word, inner) for word in title.split()], inner)])]
    lines += ["", *_flow(news_head.split(), columns)]
    for line in news.split("\n"):
        lines += _flow(line.split(), columns) or [""]
    return "\n".join(line.rstrip() for line in lines)
