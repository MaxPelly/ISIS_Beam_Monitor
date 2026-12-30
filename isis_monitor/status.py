"""The daemon's status: built for the push site's Status page (publisher.py
sends it), and as text for `isis-monitor status`.

build() is a pure function of the daemon's state; see the push site's
status.py for the payload's layout (version 1). Beams and instruments with
no live reading are sent as unknown, never as zero, so a feed outage doesn't
look like the beam going off.
"""
import math
import re
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

from isis_monitor import __version__
from isis_monitor.daemon_state import HISTORY_WINDOW, MCR_NEWS_PLACEHOLDER, DaemonState
from isis_monitor.messages import get_timezone, sparkline_chars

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
    for target in state.beams:
        name = target.name
        beam = state.beam_states[name]
        known = beam["power"] != "unknown"
        beams.append({
            "name": name,
            "current": _number(float(beam["current"])) if known else None,
            "power": _text(beam["power"], SHORT),
            "unit": target.unit,
            "mode": _text(state.beam_modes.get(name, ""), SHORT) or None,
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


SPARK_BINS = 3  # 10-minute bins per sparkline character: 48 characters for 24h
TITLE_WIDTH = 40


def _cells(text: str) -> int:
    """The terminal columns `text` takes: two for a wide character (e.g. an emoji), none for a combining one."""
    return sum(0 if unicodedata.category(c) in ("Mn", "Me", "Cf") else
               2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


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
    # An older daemon, still running, sends no unit or mode
    beams = [(b["name"], number(b["current"]), b.get("unit", "µA"), b["power"], f"since {local(b['since'])}" if b["since"] else "",
              f"mode: {b['mode']}" if b.get("mode") else "", [v for v, _ in b["history"]["values"]]) for b in status["beams"]]
    instruments = []
    for inst in status["instruments"]:
        target = "" if inst["target"] is None else f"/{'≈' if inst['auto'] else ''}{inst['target']:.0f}"
        instruments.append((inst["name"], inst["beam"], inst["run_number"] or "-", inst["run_state"] or "?",
                            number(inst["counts"]) + target, inst["title"]))
    seen = f" (since {local(status['mcr']['seen_at'], '%a %d %b %H:%M')})" if status["mcr"]["seen_at"] else ""
    news_head, news = f"MCR news{seen}:", status["mcr"]["news"] or "(none yet)"

    lines = [f"{' '.join(head)} {health}", ""]
    longest = max(len(name) for name, *_ in beams)
    for name, current, unit, power, since, mode, values in beams:
        line = f"{name:<{longest}} {current:>7} {unit}  {power:<8}{since:<13}{_spark(values, len(values) or 1)}"
        lines.append(f"{line.rstrip()}  {mode}".rstrip())
    width = max([12] + [len(name) + 2 for name, *_ in instruments])
    lines += ["", f"{'Instrument':<{width}}{'Beam':<6}{'Run':<10}{'State':<11}{'µA·h':>13}  Title"]
    for name, beam, run, state, counts, title in instruments:
        title = title if len(title) <= TITLE_WIDTH else title[:TITLE_WIDTH - 1] + "…"
        lines.append(f"{name:<{width}}{beam:<6}{run:<10}{state:<11}{counts:>13}  {title}".rstrip())
    lines += ["", news_head]
    if not columns or max(map(_cells, lines)) <= columns:  # the news is free text, so has no say
        return "\n".join([*lines, news])

    inner = columns - 2  # less the indent under an instrument's name
    lines = _flow(head, columns) + _flow(re.split("(?<=,) ", health), columns) + [""]
    for name, current, unit, power, since, mode, values in beams:
        lines += _flow([f"{name:<{longest}} {current:>5} {unit}", f"{power:<7}", since, mode], columns)
        lines += filter(None, [_spark(values, columns)])
    lines.append("")
    for name, beam, run, state, counts, title in instruments:
        facts = [name, beam, f"run {run}", "state ?" if state == "?" else state, f"{counts} µA·h"]
        lines.append("\n  ".join(_flow(facts, inner, "  ") + _flow(title.split(), inner)))
    lines += ["", *_flow(news_head.split(), columns)]
    for line in news.split("\n"):
        lines += _flow(line.split(), columns) or [""]
    return "\n".join(line.rstrip() for line in lines)
