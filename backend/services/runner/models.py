"""The models a runner may use: which one to pick, quota pauses, and what a failed request means.

Part of the agent runner (services/agent_runner.py): ``AgentRunner`` inherits this mixin. Moved here unchanged
from that module; ``self`` is the runner.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from services import agent_cli
from services.runner.common import QUOTA_MARGIN, QUOTA_CACHE_SECONDS, _human


class ModelsMixin:
    def _exe(self) -> Optional[List[str]]:
        engine = self.config["engine"]
        return self.exe_override.get(engine) or agent_cli.engine_command(engine)

    def _models(self) -> List[str]:
        out = [self.config["model"] or ""]
        for m in self.config["fallback_models"] or []:
            m = (m or "").strip()
            if m and m not in out:
                out.append(m)
        return out

    def _probing_set(self) -> set:
        """Return the lock-protected set of model keys currently probing quota (lazy init for __new__ instances)."""
        probing = getattr(self, "_quota_probing", None)
        if probing is None:
            probing = set()
            self._quota_probing = probing
        return probing

    def _available(self, model: str) -> bool:
        with self.lock:
            key = model or "default"
            probing = getattr(self, "_quota_probing", None)
            if probing and key in probing:
                return False
            return self.pauses.get(key, 0) <= time.time()

    def _pick(self, lane: Optional[int] = None) -> Tuple[Optional[str], float]:
        """The first usable model. With ``lane`` (about to start an episode): the provider's quota is
        checked first, and after a pause only one lane at a time tests whether a model is back."""
        if lane is not None:
            self._check_quota()
        now = time.time()
        with self.lock:
            probing = getattr(self, "_quota_probing", None)
            waits = []
            for m in self._models():
                key = m or "default"
                until = self.pauses.get(key, 0)
                if until > now:
                    waits.append(until - now)
                    continue
                if probing and key in probing:
                    waits.append(5.0)
                    continue
                if key in self.recovering:
                    owner = self.recovering[key]
                    if lane is not None and owner not in (None, lane):
                        waits.append(10.0)
                        continue
                    if lane is not None:
                        self.recovering[key] = lane
                return m, 0.0
        return None, min(waits) if waits else 60.0

    def _release_probe(self, model: Optional[str], lane: int) -> None:
        with self.lock:
            key = model or "default"
            if self.recovering.get(key) == lane:
                self.recovering[key] = None

    def _pause(self, model: str, seconds: float, why: str, group: Optional[List[str]] = None) -> None:
        until_ts = time.time() + seconds
        keys = sorted({(m or "default") for m in (group or [model])})
        with self.lock:
            fresh = [k for k in keys if self.pauses.get(k, 0) < until_ts - 60]
            for k in keys:
                self.pauses[k] = max(self.pauses.get(k, 0), until_ts)
                self.recovering[k] = None
        if not fresh:
            return
        self._save()
        until = datetime.now() + timedelta(seconds=seconds)
        self.log(f"{why} — {', '.join(keys)} paused until {until:%H:%M} ({_human(seconds)}).", "warn")
        try:
            from utils import telemetry
            telemetry.record_agy_quota_event(
                "pause",
                model=",".join(keys),
                pause_seconds=seconds,
                reason=why,
            )
        except Exception:
            pass

    def _recovered(self, model: str) -> None:
        with self.lock:
            self.recovering.pop(model or "default", None)
            self.quota_streak[model or "default"] = 0

    def quota_status(self, force: bool = False) -> Optional[Dict]:
        if self.config["engine"] != "antigravity" or self.quota_unsupported:
            return None
        wait_event: Optional[threading.Event] = None
        fetch_event: Optional[threading.Event] = None
        exe: Optional[List[str]] = None
        with self.quota_lock:
            if self.quota_unsupported:
                return None
            fresh = self.quota and time.time() - self.quota["fetched"] < QUOTA_CACHE_SECONDS
            if not force and fresh:
                return self.quota if self.quota["groups"] else None
            in_flight = getattr(self, "_quota_fetch_event", None)
            if in_flight is not None:
                wait_event = in_flight
            else:
                fetch_event = threading.Event()
                self._quota_fetch_event = fetch_event
                exe = self._exe()

        if wait_event is not None:
            wait_event.wait(timeout=agent_cli.QUOTA_TIMEOUT + 2.0)
            with self.quota_lock:
                return self.quota if self.quota and self.quota["groups"] else None

        groups = None
        mark_unsupported = False
        try:
            groups = agent_cli.antigravity_quota(exe) if exe else None
        finally:
            new_quota = {"groups": groups or [], "fetched": time.time()}  # failures are cached too
            with self.lock:
                self.quota = new_quota
            with self.quota_lock:
                if groups == []:
                    self.quota_unsupported = True
                    mark_unsupported = True
                self._quota_fetch_event = None
                if fetch_event is not None:
                    fetch_event.set()

        if mark_unsupported:
            self.log("Antigravity has no /quota report in this version; quota is tracked from errors only.", "warn")
        if groups:
            try:
                from utils import telemetry
                for g in groups:
                    if not isinstance(g, dict):
                        continue
                    pct = g.get("pct")
                    if pct is None:
                        pct = g.get("remaining_pct")
                    if pct is None:
                        pct = g.get("remaining")
                    telemetry.record_agy_quota_event(
                        "probe",
                        group_name=str(g.get("name") or g.get("group") or g.get("label") or ""),
                        quota_pct=pct,
                    )
            except Exception:
                pass
        return new_quota if new_quota["groups"] else None

    def _quota_group(self, model: str) -> Tuple[Optional[Dict], List[str]]:
        q = self.quota_status()
        if not q:
            return None, [model]
        group = agent_cli.group_of(model, q["groups"])
        if not group:
            return None, [model]
        members = [m for m in self._models() if agent_cli.group_of(m, q["groups"]) is group]
        return group, sorted(members) or [model]

    def _check_quota(self) -> None:
        """Pause models whose quota group the provider reports as used up (no request is spent)."""
        for m in self._models():
            if not self._available(m):
                continue
            group, members = self._quota_group(m)
            until = agent_cli.exhausted_until(group) if group else None
            if until and until > time.time():
                self._pause(m, until - time.time() + QUOTA_MARGIN,
                            f"{group['name']}: quota used up (reported by Antigravity)", group=members)

    def _failure(self, reply: agent_cli.Reply, model: str, lane: int, what: str) -> None:
        kind = reply.failure
        if kind == "stopped":
            return
        key = model or "default"
        if kind == "auth":
            self._finish("error", f"{agent_cli.ENGINES[self.config['engine']]} is not signed in or not allowed: "
                                  f"{reply.message[:200]} — sign in (run the CLI once in a terminal), then start again.",
                         "error")
            return
        if kind == "quota":
            with self.lock:
                probing = self._probing_set()
                if self.pauses.get(key, 0) > time.time() or key in probing:
                    return  # another lane already reported or is probing this quota stop
                probing.add(key)
                self.session["quota_hits"] += 1
                streak = self.quota_streak.get(key, 0) + 1
                self.quota_streak[key] = streak
            try:
                members = [model]
                if self.config["engine"] == "antigravity":  # ask when it refills, for the whole quota group
                    self.quota_status(force=True)
                    group, members = self._quota_group(model)
                    until = (agent_cli.exhausted_until(group) or agent_cli.exhausted_until(group, 0.10)) if group else None
                    if until and until > time.time():
                        self._pause(model, until - time.time() + QUOTA_MARGIN,
                                    f"Quota reached — {group['name']} refills at the time Antigravity reports", group=members)
                        return
                if reply.wait is not None:
                    wait, how = reply.wait + QUOTA_MARGIN, "reset time from the error"
                else:
                    wait, how = min(3600, 600 * 2 ** (streak - 1)), "no reset time given; backing off"
                self._pause(model, wait, f"Quota reached ({how}): {reply.message[:160]}", group=members)
                return
            finally:
                with self.lock:
                    self._probing_set().discard(key)
        if kind == "rate":
            self._pause(model, reply.wait + 5 if reply.wait is not None else 90, f"Rate limited: {reply.message[:160]}")
            return
        with self.lock:
            self.consecutive_errors += 1
            errors = self.consecutive_errors
        self.log(f"Lane {lane + 1}: {what} failed ({reply.message[:300]}).", "error")
        if errors >= 8:
            self._finish("error", "Stopped after 8 failures in a row; see the log.", "error")
        elif errors >= 3:
            self._pause(model, 600, "Several failures in a row")
        else:
            self.stop_event.wait(20)
