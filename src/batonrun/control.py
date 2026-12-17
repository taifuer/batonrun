"""Per-turn live state, shared with independent progress and extend processes."""
from __future__ import annotations

import fcntl
import json
import math
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from batonrun.adapters.base import TOOL_CATEGORIES, OutputParser, activity_preview
from batonrun.models import TurnInfo, TurnRecord, display_text
from batonrun.private_files import private_opener


def _sidecar(turn: TurnInfo | TurnRecord, suffix: str) -> Path:
    return Path(turn.stdout_log).with_suffix("").with_suffix(suffix)


def _write(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
        name = tmp.name
        try:
            json.dump(data, tmp, separators=(",", ":"), allow_nan=False)
            tmp.close()
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)


def _read(turn: TurnInfo | TurnRecord, suffix: str) -> dict:
    try:
        with _sidecar(turn, suffix).open("rb") as stream:
            data = json.loads(stream.read(64 * 1024))
        if not isinstance(data, dict) or (data.get("task_id"), data.get("turn")) != (turn.task_id, turn.turn_number):
            return {}
        if suffix == ".control.json":
            if any(not isinstance(data[k], (float, int)) or not math.isfinite(data[k]) or data[k] < 0
                   for k in ("max_grace_sec", "grace_used_sec") if k in data):
                return {}
            if "idle_timeout_sec" in data and (
                not math.isfinite(data["idle_timeout_sec"]) or data["idle_timeout_sec"] < 0
                or any(v is not None and (not math.isfinite(v) or v < 0)
                       for v in (data["tool_idle_timeout_sec"], data["reasoning_idle_timeout_sec"]))
            ):
                return {}
            if (isinstance(data.get("open"), bool) and isinstance(data.get("grace_applied"), bool)
                    and math.isfinite(data["extended_sec"]) and data["extended_sec"] >= 0
                    and (data["deadline_at"] is None or math.isfinite(data["deadline_at"]))):
                return data
        elif (all(isinstance(data.get(k), int) and data[k] >= 0 for k in ("tools_completed", "reconnect_count", "events_seen"))
              and isinstance(data.get("last_activity"), str)
              and (data["current_tool_started_at"] is None or math.isfinite(data["current_tool_started_at"]))):
            result = {k: data[k] for k in ("tools_completed", "current_tool", "current_tool_started_at", "events_seen",
                                           "reconnect_count", "last_activity", "last_activity_at", "truncated")}
            if ("last_agent_message" in data and (data["last_agent_message"] is None or isinstance(data["last_agent_message"], str))
                    and (data.get("last_agent_message_at") is None or isinstance(data["last_agent_message_at"], str))
                    and isinstance(data.get("recent_activities"), list)
                    and all(isinstance(s, str) for s in data["recent_activities"])):
                result.update(last_agent_message=activity_preview(data["last_agent_message"] or "", 200) or None,
                              last_agent_message_at=data.get("last_agent_message_at"),
                              recent_activities=[activity_preview(s) for s in data["recent_activities"][-3:]])
            if (isinstance(data.get("rollout_bytes"), int) and data["rollout_bytes"] >= 0
                    and isinstance(data.get("rollout_updated_at"), str)):
                result.update(rollout_bytes=data["rollout_bytes"], rollout_updated_at=data["rollout_updated_at"])
            for key in ("last_productive_activity_at", "last_reconnect_at", "last_reconnect_message"):
                if key in data and (data[key] is None or isinstance(data[key], str)):
                    result[key] = activity_preview(data[key], 320) if data[key] else None
            if type(data.get("consecutive_reconnects")) is int and data["consecutive_reconnects"] >= 0:
                result.update(consecutive_reconnects=data["consecutive_reconnects"],
                              stalled_reconnect_loop=data.get("stalled_reconnect_loop") is True)
            counts = data.get("tool_counts_by_type")
            if (isinstance(counts, dict) and counts.keys() <= TOOL_CATEGORIES
                    and all(type(n) is int and n >= 0 for n in counts.values())):
                result.update(tool_counts_by_type=counts, tool_counts_partial=sum(counts.values()) != data["tools_completed"])
            messages = data.get("recent_agent_messages")
            if isinstance(messages, list) and all(
                isinstance(m, dict) and isinstance(m.get("text"), str) and isinstance(m.get("truncated"), bool)
                and (m.get("at") is None or isinstance(m["at"], str)) for m in messages[-3:]
            ):
                result["recent_agent_messages"] = [
                    dict(text=activity_preview(m["text"], 400), at=m.get("at"),
                         truncated=m["truncated"] or len(m["text"]) > 400) for m in messages[-3:]]
            if isinstance(data.get("idle_since"), (float, int)) and math.isfinite(data["idle_since"]):
                result["idle_since"] = data["idle_since"]
            return result
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        pass
    return {}


@contextmanager
def _locked(turn: TurnInfo | TurnRecord) -> Iterator[None]:
    # Replacing a locked JSON file would leave other processes locking the old inode.
    with open(_sidecar(turn, ".control.lock"), "ab", opener=private_opener) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def extend_turn(turn: TurnInfo, add: float | None, owner: Path, *, tool_idle: float | None = None,
                reasoning_idle: float | None = None) -> dict[str, Any]:
    if add is None and tool_idle is None and reasoning_idle is None:
        raise ValueError("Provide --add, --tool-idle-timeout or --reasoning-idle-timeout.")
    if add is not None and (not math.isfinite(add) or add <= 0):
        raise ValueError("--add must be positive and finite.")
    if any(v is not None and (not math.isfinite(v) or v < 0) for v in (tool_idle, reasoning_idle)):
        raise ValueError("Phase idle timeouts must be finite and nonnegative.")
    if reasoning_idle is not None and turn.agent == "check":
        raise ValueError("A check only has a tool phase. Use --tool-idle-timeout.")
    if turn.status != "running":
        raise ValueError(f"Turn {turn.turn_number} is {turn.status}; only running turns can be extended.")
    with _locked(turn):
        try:
            lease = owner.open("rb")
        except FileNotFoundError as exc:
            raise ValueError("This worker has already stopped.") from exc
        with lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass  # The wrapper still owns this exact turn.
            else:
                raise ValueError("This worker has already stopped.")
        data = _read(turn, ".control.json")
        if not data.get("open"):
            raise ValueError("This turn is not executing an extendable command.")
        if add is not None and data["deadline_at"] is None:
            raise ValueError("This turn already has an unlimited total timeout.")
        now = time.time()
        if data["deadline_at"] is not None and now >= data["deadline_at"]:
            raise ValueError("The total deadline has expired.")
        if tool_idle is not None or reasoning_idle is not None:
            if "idle_timeout_sec" not in data:
                raise ValueError("This runner does not yet support changing phase limits.")
            if tool_idle is not None:
                data["tool_idle_timeout_sec"] = tool_idle
            if reasoning_idle is not None:
                data["reasoning_idle_timeout_sec"] = reasoning_idle
        if add is not None:
            data["extended_sec"] += add
            data["deadline_at"] += add
            unused_grace = data.get("max_grace_sec", 0) - data.get("grace_used_sec", 0)
            if not math.isfinite(data["deadline_at"] + max(0, unused_grace)) or not math.isfinite(data["extended_sec"]):
                raise ValueError("Requested deadline is too large.")
        _write(_sidecar(turn, ".control.json"), data)
        return dict(task_id=turn.task_id, turn_number=turn.turn_number, added_sec=add or 0,
                    extended_sec=data["extended_sec"],
                    remaining_sec=round(data["deadline_at"] - now, 2) if data["deadline_at"] is not None else None,
                    tool_idle_timeout_sec=data.get("tool_idle_timeout_sec"),
                    reasoning_idle_timeout_sec=data.get("reasoning_idle_timeout_sec"))


class DeadlineAlerts:
    """One observer, one turn. A new deadline or new worker output re-arms the alert."""

    def __init__(self) -> None:
        self.reported: dict[str, float] = {}

    def observe(self, upcoming: dict[str, float]) -> list[str]:
        changed = [reason for reason, deadline in upcoming.items() if self.reported.get(reason) != deadline]
        self.reported = upcoming
        return changed


def _timeout_fields(now: float, deadline: float | None, total_limit: float | None,
                    idle_since: float | None, idle_limit: float | None, idle_reason: str,
                    alerts: DeadlineAlerts | None) -> dict[str, Any]:
    active = {}
    if deadline is not None:
        active["total"] = (deadline, total_limit)
    if idle_limit and idle_since is not None:
        active[idle_reason] = (idle_since + idle_limit, idle_limit)
    # Short test/check deadlines get a proportional window, long ones a two-minute warning.
    upcoming = {key: end for key, (end, limit) in active.items()
                if 0 < end - now <= (min(120, limit / 4) if limit else 90)}
    reason = min(upcoming, key=upcoming.get) if upcoming else None
    triggered = alerts.observe(upcoming) if alerts is not None else []
    elapsed = max(0, now - idle_since) if idle_since is not None else None
    return dict(remaining_sec=round(max(0, deadline - now), 2) if deadline is not None else None,
                near_timeout=deadline is not None and deadline - now <= 90,
                near_timeout_reason=reason,
                near_timeout_remaining_sec=round(upcoming[reason] - now, 2) if reason else None,
                timeout_alert=bool(triggered), timeout_alert_reasons=triggered,
                idle_timeout_sec=idle_limit,
                idle_elapsed_sec=round(elapsed, 2) if elapsed is not None else None,
                idle_remaining_sec=round(max(0, idle_limit - elapsed), 2) if idle_limit and elapsed is not None else None)


def progress_fields(turn: TurnInfo | TurnRecord | None, alerts: DeadlineAlerts | None = None) -> dict[str, Any]:
    data = _read(turn, ".progress.json") if turn and turn.stdout_log else {}
    control = _read(turn, ".control.json") if turn and turn.stdout_log else {}
    running = turn is not None and turn.status == "running" and control.get("open", False)
    now = time.time()
    deadline = control.get("deadline_at")
    started = data.get("current_tool_started_at")
    idle_since = data.pop("idle_since", None)
    data.pop("current_tool_started_at", None)
    phase = None
    idle_limit = None
    idle_reason = "idle"
    if running and "idle_timeout_sec" in control and idle_since is not None:
        phase = "tool" if turn.agent == "check" or data.get("current_tool") is not None else "reasoning"
        idle_limit = control.get(f"{phase}_idle_timeout_sec")
        if idle_limit is None:
            idle_limit = control["idle_timeout_sec"]
        else:
            idle_reason = f"{phase}_idle"
    if not running and data:
        data["current_tool"] = None
    total = control.get("total_limit_sec")
    if not isinstance(total, (float, int)) or total <= 0:
        total = None
    else:
        total += control.get("extended_sec", 0) + control.get("grace_used_sec", 0)
    data.update(_timeout_fields(now, deadline if running else None, total, idle_since if phase else None,
                                idle_limit, idle_reason, alerts))
    data.update(phase=phase,
                current_tool_elapsed_sec=round(max(0, now - started), 2) if running and started is not None else None,
                extended_sec=control.get("extended_sec", 0), grace_applied=control.get("grace_applied", False),
                grace_used_sec=control.get("grace_used_sec"), max_grace_sec=control.get("max_grace_sec"))
    return data


def activity_fields(turn: TurnRecord) -> dict[str, Any]:
    """Also expose the final activity snapshot on short and full receipts."""
    data = _read(turn, ".progress.json") if turn.stdout_log else {}
    return {k: data[k] for k in ("last_productive_activity_at", "last_reconnect_at",
                                  "last_reconnect_message", "consecutive_reconnects",
                                  "stalled_reconnect_loop") if k in data}


class TurnControl:
    def __init__(self, turn: TurnRecord, deadline: float | None, parser: OutputParser | None = None,
                 *, grace: float = 0, max_grace: float | None = None, heartbeat_sec: float = 0,
                 heartbeat_file: Path | None = None, on_publish: Callable[[], None] | None = None) -> None:
        self.turn = turn
        self.original = self.deadline = deadline
        self.parser = parser
        self.on_publish = on_publish
        self.grace = grace
        self.max_grace = grace if max_grace is None else max_grace
        self._require_success = max_grace is not None
        self._grace_used = 0.0
        self._grants = 0
        self._granted_at_completion = 0
        self._heartbeat_sec = heartbeat_sec or (60 if heartbeat_file else 0)
        self._heartbeat_path = heartbeat_file
        self._heartbeat_stream = None
        self._reported_stall = False
        self.last_received: float | None = None
        self._productive: float | None = None
        self._alerts = DeadlineAlerts()
        self._next_write = 0.0
        self._next_read = 0.0
        self._idle_start: float | None = None
        self._idle_base = 0.0
        self._tool_idle: float | None = None
        self._reasoning_idle: float | None = None
        self._last_activity: float | None = None
        self._snapshot: dict | None = None
        self._identity = dict(task_id=turn.task_id, turn=turn.turn_number)
        self._closed = False

    def __enter__(self) -> TurnControl:
        now = time.monotonic()
        # Persist an epoch timestamp for observers and only *increments* for the
        # runner. Wall-clock adjustments cannot shorten its monotonic timer.
        self._epoch_offset = time.time() - now
        self._total_limit = max(0, self.original - now) if self.original is not None else None
        self._next_heartbeat = now + self._heartbeat_sec
        data = dict(**self._identity, open=True, total_limit_sec=self._total_limit, extended_sec=0.0, grace_applied=False,
                    grace_used_sec=0.0, max_grace_sec=self.max_grace,
                    deadline_at=self._epoch_offset + self.original if self.original is not None else None)
        _write(_sidecar(self.turn, ".control.json"), data)
        if self._heartbeat_path is not None:
            try:
                self._heartbeat_stream = open(self._heartbeat_path, "x", encoding="utf-8", opener=private_opener)
            except OSError:
                self.close_deadline()
                raise
        return self

    def start_idle(self, start: float, base: float, tool: float | None, reasoning: float | None) -> None:
        self._idle_start = start
        self._idle_base, self._tool_idle, self._reasoning_idle = base, tool, reasoning
        with _locked(self.turn):
            data = _read(self.turn, ".control.json")
            data.update(idle_timeout_sec=base,
                        tool_idle_timeout_sec=tool, reasoning_idle_timeout_sec=reasoning)
            _write(_sidecar(self.turn, ".control.json"), data)

    def idle_limit(self, now: float) -> tuple[float, str]:
        if now >= self._next_read:
            self._read_idle_limits()
            self._next_read = now + 0.4
        return self._phase_limit()

    def _read_idle_limits(self) -> None:
        data = _read(self.turn, ".control.json")
        if data and self.original is not None:
            self.deadline = self.original + data["extended_sec"] + self._grace_used
        if "idle_timeout_sec" in data:
            self._tool_idle = data["tool_idle_timeout_sec"]
            self._reasoning_idle = data["reasoning_idle_timeout_sec"]

    def _phase_limit(self) -> tuple[float, str]:
        if self.parser is None or self.parser.current_tool is not None:
            if self._tool_idle is not None:
                return self._tool_idle, "tool_idle"
        elif self._reasoning_idle is not None:
            return self._reasoning_idle, "reasoning_idle"
        return self._idle_base, "idle"

    def expire_idle(self, now: float, last_activity: float) -> str | None:
        # A concurrent update acknowledged before termination must win.
        with _locked(self.turn):
            self._read_idle_limits()
            limit, reason = self._phase_limit()
            if not limit or now - last_activity < limit:
                return None
            self._close_locked()
            return reason

    def _timestamp(self, value: float | None) -> str | None:
        if value is not None:
            return datetime.fromtimestamp(self._epoch_offset + value, timezone.utc).isoformat()
        return None

    def publish(self, last_output: float | None, *, force: bool = False, provisional: float | None = None) -> None:
        if last_output is not None:
            self._productive = last_output
        self._last_activity = self._productive
        if provisional is not None:
            self._last_activity = max(provisional, self._productive or provisional)
        if self.parser and self.parser.reconnect_count != (self._snapshot or {}).get("reconnect_count", 0):
            force = True
        now = time.monotonic()
        if not force and now < self._next_write:
            return
        self._next_write = now + 0.4
        if self.on_publish is not None:
            self.on_publish()
        parser = self.parser
        activity = self._last_activity
        since = activity if activity is not None else self._idle_start
        snapshot = dict(**self._identity, tools_completed=parser.tools_completed if parser else 0,
                        current_tool=parser.current_tool if parser else None,
                        current_tool_started_at=parser.current_tool_started_at if parser else None,
                        events_seen=parser.parsed.event_count if parser else 0, reconnect_count=parser.reconnect_count if parser else 0,
                        last_activity=activity_preview(parser.last_activity) if parser else "", truncated=False,
                        idle_since=self._epoch_offset + since if since is not None else None,
                        last_activity_at=self._timestamp(self.last_received or activity),
                        last_productive_activity_at=self._timestamp(self._productive))
        if parser:
            snapshot.update(parser.reconnect_fields())
            snapshot.update(parser.progress_messages())
            snapshot.update(parser.rollout_activity)
        if snapshot != self._snapshot:
            _write(_sidecar(self.turn, ".progress.json"), snapshot)
            self._snapshot = snapshot

    def emit(self, message: dict[str, Any]) -> None:
        try:
            print(display_text(json.dumps(message, ensure_ascii=False)),
                  file=self._heartbeat_stream or sys.stderr, flush=True)
        except (OSError, ValueError):
            self._heartbeat_sec = 0
            self.turn.warnings.append("Could not write heartbeat. Monitoring output disabled.")

    def warn(self, message: str) -> None:
        if self._heartbeat_sec:
            self.emit(dict(event="warning", task_id=self.turn.task_id, turn_number=self.turn.turn_number,
                           message=message))
        else:
            print(display_text(f"WARNING: {message}"), file=sys.stderr, flush=True)

    def heartbeat(self, now: float) -> None:
        if not self._heartbeat_sec or self._closed or self._idle_start is None:
            return
        limit, reason = self._phase_limit()
        since = self._last_activity if self._last_activity is not None else self._idle_start
        total = self._total_limit + (self.deadline - self.original) if self.original is not None else None
        times = _timeout_fields(now, self.deadline, total, since, limit, reason, self._alerts)
        reconnect = self.parser.reconnect_fields() if self.parser else {}
        stalled = reconnect.get("stalled_reconnect_loop", False)
        notify = stalled and not self._reported_stall
        self._reported_stall = stalled
        if now >= self._next_heartbeat:
            self._next_heartbeat = now + self._heartbeat_sec
        elif not times["timeout_alert"] and not notify:
            return
        parser = self.parser
        message = dict(event="heartbeat", task_id=self.turn.task_id, turn_number=self.turn.turn_number,
                       elapsed_sec=round(now - self._idle_start, 2),
                       phase="tool" if parser is None or parser.current_tool else "reasoning",
                       tools_completed=parser.tools_completed if parser else 0,
                       reconnect_count=parser.reconnect_count if parser else 0,
                       last_agent_message=parser.last_agent_message if parser else None,
                       last_productive_activity_at=self._timestamp(self._productive), **reconnect, **times)
        if parser:
            message.update(parser.rollout_activity)
        self.emit(message)

    def total_expired(self, now: float, *, allow_grace: bool) -> bool:
        if self.deadline is None:
            return False
        parser = self.parser
        grant = min(self.grace, self.max_grace - self._grace_used)
        active = (grant > 0 and parser is not None
                  and parser.tools_completed > self._granted_at_completion and parser.last_tool_completed_at is not None
                  and now - parser.last_tool_completed_at <= 30 and parser.last_tool_success is not False
                  and (not self._require_success or parser.last_tool_success is True))
        # A small repeatable grant must move the deadline outside its early window.
        early_window = min(120, self.grace / 2) if self._require_success else 120
        early = active and parser.current_tool is not None
        if now < self.deadline and not (early and self.deadline - now <= early_window):
            return False
        # Consult the control file only at expiry or when eligible for early grace.
        # Serialize this decision with extend so an acknowledged extension wins.
        with _locked(self.turn):
            data = _read(self.turn, ".control.json")
            if not data:
                return now >= self.deadline
            if not data.get("open"):
                return True
            self.deadline = self.original + data["extended_sec"] + self._grace_used
            expired = now >= self.deadline
            if active and "idle_timeout_sec" in data and self._idle_start is not None:
                # An acknowledged phase-limit change can precede our next periodic read.
                self._tool_idle = data["tool_idle_timeout_sec"]
                self._reasoning_idle = data["reasoning_idle_timeout_sec"]
                limit, _ = self._phase_limit()
                since = self._last_activity if self._last_activity is not None else self._idle_start
                allow_grace = not limit or now - since < limit
            within_window = expired or (early and self.deadline - now <= early_window)
            if active and allow_grace and within_window and now < self.deadline + grant:
                self._granted_at_completion = parser.tools_completed
                self._grace_used = min(self.max_grace, self._grace_used + grant)
                self._grants += 1
                self.deadline = self.original + data["extended_sec"] + self._grace_used
                data.update(deadline_at=self._epoch_offset + self.deadline, grace_applied=True, grace_used_sec=self._grace_used)
            elif expired:
                data["open"] = False
                self._closed = True
            else:
                return False
            _write(_sidecar(self.turn, ".control.json"), data)
            return not data["open"]

    def close_deadline(self) -> None:
        if self._closed:
            return
        with _locked(self.turn):
            self._close_locked()

    def _close_locked(self) -> None:
        data = _read(self.turn, ".control.json")
        if data.get("open"):
            data["open"] = False
            _write(_sidecar(self.turn, ".control.json"), data)
        self._closed = True

    def __exit__(self, *exc: object) -> None:
        if self._heartbeat_stream:
            try:
                self._heartbeat_stream.close()
            except OSError:
                self.turn.warnings.append("Could not flush the heartbeat file.")
        self.close_deadline()
        self.publish(None, force=True)
        if self._grants:
            self.turn.warnings.append(f"Granted {self._grace_used:g}s total-time grace across {self._grants} extension(s).")
