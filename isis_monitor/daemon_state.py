from __future__ import annotations

import contextlib
import json
import logging
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Callable, Deque, Dict, Iterable, List, Optional, Tuple

from isis_monitor import instlist
from isis_monitor.config import DEFAULT_BEAMS, BeamTargetConfig
from isis_monitor.runs import saved_number, saved_time

logger = logging.getLogger(__name__)

MCR_NEWS_PLACEHOLDER = "Waiting for initial MCR news..."
# Beam history kept in memory: as much as the status and the daily summary
# read. The database keeps [DAEMON] retention_days.
HISTORY_WINDOW = timedelta(hours=24)

# How far back run completions are kept in the snapshot: the daily summary
# covers runs over the last 24h, so older ones don't survive a restart.
RUN_COMPLETIONS_WINDOW = timedelta(hours=24)


class DaemonState:
    """The daemon's in-memory state: beams and their history, MCR news,
    health and recent run completions. Confined to the event-loop thread
    (it isn't thread-safe)."""

    def __init__(self, instrument_names: Iterable[str] = (), beams: Tuple[BeamTargetConfig, ...] = DEFAULT_BEAMS):
        self.beams = beams
        self.beam_states: Dict[str, Dict[str, object]] = {
            beam.name: {"current": 0.0, "power": "unknown"} for beam in self.beams
        }
        # The mode of each beam's machine, e.g. "User", where there is one. Not saved: PVWS re-sends it on connecting.
        self.beam_modes: Dict[str, str] = {}
        self.history: Dict[str, Deque[Tuple[datetime, float, str]]] = {
            # Bounded by trim_history_before(), which the daemon calls every sample_interval
            beam.name: deque() for beam in self.beams
        }
        self.mcr_news = MCR_NEWS_PLACEHOLDER
        self.mcr_news_at: Optional[datetime] = None  # when this run of the daemon last saw it change
        self.instrument_names = frozenset(instrument_names)
        # Each instrument tracker's live view (its snapshot plus its effective
        # beam target), set by run_daemon once BeamMonitor exists; the trackers
        # are the only record of their state.
        self.instruments: Callable[[], Dict[str, dict]] = dict
        # Their entries from the restored snapshot, for BeamMonitor.restore_instruments
        self.saved_instruments: Dict[str, object] = {}
        # (time, instrument, run number, µA·h)
        self.run_completions: Deque[Tuple[datetime, str, str, float]] = deque(maxlen=2000)
        # The last good CS:INSTLIST, so a restart starts with the right PV prefixes
        self.instlist: instlist.Instruments = {}
        # Since when the push site has been down, if Teams has been told (see publisher.OutageWatch)
        self.push_down_since: Optional[datetime] = None
        self.health: Dict[str, str] = {
            "daemon": "starting",
            "beam": "unknown",
            "mcr": "unknown",
        }
        for beam in self.beams:
            self.health.setdefault(beam.feed, "unknown")

    def update_beam_state(self, beam: str, current: float, power: str) -> None:
        if beam not in self.beam_states:
            return
        self.beam_states[beam] = {"current": float(current), "power": str(power)}

    def append_beam_sample(
        self,
        beam: str,
        current: float,
        power: str,
        ts: Optional[datetime] = None,
    ) -> None:
        ts = ts or datetime.now(timezone.utc)
        if beam in self.history:
            self.history[beam].append((ts, float(current), str(power)))

    def sample_all_currents(self, ts: Optional[datetime] = None) -> List[Tuple[datetime, str, float, str]]:
        """Append the latest value of every beam to its history; return the
        rows as (timestamp, beam, current, power) for persisting. Beams with
        no live reading ("unknown", e.g. just after reconnecting) are skipped."""
        ts = ts or datetime.now(timezone.utc)
        rows = []
        for beam in self.beams:
            state = self.beam_states[beam.name]
            # While a beam's feed is down its value is stale, and sampling it would
            # count as beam time in the daily summary; leave a gap instead.
            if state["power"] != "unknown" and self.health.get(beam.feed) == "connected":
                rows.append((ts, beam.name, float(state["current"]), str(state["power"])))
        for _, beam, current, power in rows:
            self.append_beam_sample(beam, current, power, ts=ts)
        return rows

    def trim_history_before(self, cutoff: datetime) -> None:
        for samples in self.history.values():
            while samples and samples[0][0] < cutoff:
                samples.popleft()

    def update_mcr_news(self, news: str) -> None:
        self.mcr_news, self.mcr_news_at = news, datetime.now(timezone.utc)

    def update_health(self, component: str, status: str) -> None:
        # Monitors re-report the same status on every successful poll; only
        # actual transitions are a change.
        if self.health.get(component) == status:
            return
        self.health[component] = status
        if status != "connected":
            # No readings arrive without a beam's feed, so its last one can't be
            # trusted; PVWS re-sends every value once it reconnects.
            for beam in self.beams:
                if beam.feed == component:
                    self.update_beam_state(beam.name, float(self.beam_states[beam.name]["current"]), "unknown")
                    self.beam_modes.pop(beam.name, None)

    def record_run_completed(self, instrument: str, ts: datetime, run_number: str, uah: float) -> None:
        """Record a completed run and the µA·h it collected (ignored for an unknown instrument)."""
        if instrument in self.instrument_names:
            self.run_completions.append((ts, instrument, run_number, uah))

    def runs_completed_since(self, since: datetime, instruments: Iterable[str]) -> Dict[str, Tuple[int, float]]:
        """Each of `instruments`' runs completed at or after `since`, and their µA·h."""
        totals = {name: (0, 0.0) for name in instruments}
        for ts, name, _number, uah in self.run_completions:
            if ts >= since and name in totals:
                runs, total = totals[name]
                totals[name] = (runs + 1, total + uah)
        return totals

    def snapshot(self) -> dict:
        cutoff = datetime.now(timezone.utc) - RUN_COMPLETIONS_WINDOW
        return {
            "beam_states": {beam: dict(state) for beam, state in self.beam_states.items()},
            "mcr_news": self.mcr_news,
            "instruments": self.instruments(),
            "run_completions": [
                [ts.isoformat(), name, number, uah]
                for ts, name, number, uah in self.run_completions if ts >= cutoff
            ],
            "instlist": instlist.to_snapshot(self.instlist),
            "push_down_since": self.push_down_since.isoformat() if self.push_down_since else None,
        }

    def restore_from_snapshot_json(self, raw: Optional[str]) -> None:
        if not raw:
            return
        try:
            snap = json.loads(raw)
        except ValueError:  # JSONDecodeError, or an integer too long to read
            snap = None
        if not isinstance(snap, dict):
            logger.warning("Corrupt daemon state snapshot, starting fresh.")
            return
        beam_states = snap.get("beam_states")
        for beam in self.beam_states:
            try:
                current = saved_number(beam_states[beam]["current"])
            except (TypeError, KeyError, ValueError):  # missing or malformed: keep the default
                continue
            # The power is left "unknown" until the beam's feed connects: the
            # saved one may be long out of date.
            self.beam_states[beam] = {"current": current, "power": "unknown"}
        self.mcr_news = str(snap.get("mcr_news", self.mcr_news))
        saved = snap.get("instruments")
        saved = saved if isinstance(saved, dict) else {}
        self.saved_instruments = {k: v for k, v in saved.items() if k in self.instrument_names}
        self._restore_run_completions(snap.get("run_completions"))
        self.instlist = instlist.from_snapshot(snap.get("instlist"))
        with contextlib.suppress(TypeError, ValueError):  # missing (an older snapshot), None or malformed
            self.push_down_since = saved_time(snap.get("push_down_since"))

    def _restore_run_completions(self, saved: object) -> None:
        """Restore recent completions of instruments still in the config."""
        if not isinstance(saved, list):
            return
        cutoff = datetime.now(timezone.utc) - RUN_COMPLETIONS_WINDOW
        skipped = 0
        for entry in saved:
            try:
                text, name, number, uah = entry
                ts = saved_time(text)
                uah = saved_number(uah)
                if not isinstance(number, str):
                    raise TypeError("run number isn't text")
                wanted = name in self.instrument_names and ts >= cutoff
            except (TypeError, ValueError):  # includes an unhashable name, or an older 3-item entry
                skipped += 1
                continue
            if wanted:
                self.run_completions.append((ts, name, number, uah))
        if skipped:
            logger.warning(f"Skipped {skipped} malformed run completion(s) in snapshot")
