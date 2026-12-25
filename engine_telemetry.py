# -*- coding: utf-8 -*-
"""AccountRunner 的遥测/摘要 mixin（从 engine.py 拆出，保持原有行为）。"""
from __future__ import annotations

import logging
import time

from domain import (
    MODE_OBSERVE, MODE_WATCH, OUTCOME_AUTH, OUTCOME_ERROR, OUTCOME_ORDERED,
    OUTCOME_STOPPED, OUTCOME_UNCERTAIN, OUTCOME_VALIDATED,
)
from logging_utils import redact_text
from query import train_type_key
from server_clock import format_china_time


class TelemetryMixin:

    def _build_telemetry_config(self) -> dict:
        t = self.target
        p = self.policy
        return {
            "mode": self.mode,
            "observe_only": bool(self.mode == MODE_OBSERVE),
            "train_date": t.train_date,
            "from_station_code": str(t.from_code or "").upper(),
            "to_station_code": str(t.to_code or "").upper(),
            "from_station": t.from_station,
            "to_station": t.to_station,
            "route_option_count": len(t.route_options()),
            "seat_priority": list(t.seats or []),
            "train_whitelist_count": len(t.trains or ()),
            "exclude_train_count": len(t.exclude_trains or ()),
            "train_types": list(t.train_types or ()),
            "time_mode": (
                "exact" if (
                    t.depart_from == t.depart_to
                    or t.arrive_from == t.arrive_to
                ) else "range"
            ),
            "depart_window": "%s-%s" % (t.depart_from, t.depart_to),
            "arrive_window": "%s-%s" % (t.arrive_from, t.arrive_to),
            "passenger_count": len(t.passengers or ()),
            "max_retry": int(t.max_retry),
            "turbo_sale": bool(getattr(p, "turbo_sale", False)),
            "sale_interval_ms": round(float(getattr(p, "sale_interval", 0.0)) * 1000.0, 1),
            "turbo_transaction_gap_ms": round(
                float(getattr(p, "turbo_transaction_gap", 0.0)) * 1000.0, 1
            ),
            "transaction_gap_ms": round(float(getattr(p, "transaction_gap", 0.0)) * 1000.0, 1),
            "poll_interval_ms": round(float(getattr(p, "poll_interval", 0.0)) * 1000.0, 1),
            "sale_lead_ms": round(float(getattr(p, "sale_lead_seconds", 0.0)) * 1000.0, 1),
            "sale_window_ms": round(float(getattr(p, "sale_window_seconds", 0.0)) * 1000.0, 1),
            "sort_by": t.sort_by,
        }

    def _telemetry_sale_offset_ms(self):
        if self._sale_epoch is None:
            return None
        try:
            return round((float(self.clock.now()) - float(self._sale_epoch)) * 1000.0, 1)
        except Exception:
            return None

    def _telemetry_event(self, event: str, **data) -> None:
        tele = self._telemetry
        if tele is None:
            return None
        try:
            tele.record_event(
                event, data=data, run_id=self._run_id, version=self._version,
                mode=self.mode, config_hash=self._telemetry_config_hash,
                sale_offset_ms=self._telemetry_sale_offset_ms(),
            )
        except Exception:
            pass

    def _telemetry_timeline_sink(self, record: dict) -> None:
        tele = self._telemetry
        if tele is None:
            return
        # 高频 DEBUG 时间线（poll_send/round_routes/poll_wait）不逐条入 JSONL，
        # 只用每 10 轮聚合的 poll_round 与状态变化事件，控制长跑事件体积。
        try:
            if int(record.get("level", logging.INFO)) < logging.INFO:
                return
        except Exception:
            pass
        try:
            tele.record_timeline(
                record, run_id=self._run_id, version=self._version,
                mode=self.mode, config_hash=self._telemetry_config_hash,
            )
        except Exception:
            pass
        try:
            event = str(record.get("event") or "")
            fields = record.get("fields") or {}
            sale_off = record.get("sale_offset")
            st = self._telemetry_state
            if event == "clock_sync_done":
                off = fields.get("offset")
                unc = fields.get("uncertainty")
                st["clock"].update({
                    "coarse_offset_ms": round(float(off) * 1000.0, 1) if off is not None else None,
                    "uncertainty_ms": round(float(unc) * 1000.0, 1) if unc is not None else None,
                })
            elif event == "clock_precise_done":
                off = fields.get("offset")
                unc = fields.get("uncertainty")
                st["clock"].update({
                    "precise_offset_ms": round(float(off) * 1000.0, 1) if off is not None else None,
                    "precise_gap_ms": fields.get("gap_ms"),
                    "rtt_median_ms": fields.get("rtt_ms"),
                    "uncertainty_ms": round(float(unc) * 1000.0, 1) if unc is not None else None,
                    "precise_used": True,
                    "precise_samples": int(fields.get("samples", 0) or 0),
                    "precise_total_records": int(fields.get("total_records", 0) or 0),
                    "precise_errors": int(fields.get("errors", 0) or 0),
                    "precise_attempts": int(fields.get("attempts", 1) or 1),
                    "precise_method": str(fields.get("method", "midpoint")),
                })
            elif event == "boundary_burst_ready":
                st["boundary_burst"]["connections"] = int(fields.get("connections", 0) or 0)
            elif event == "boundary_burst_start":
                st["boundary_burst"].update({
                    "enabled": True,
                    "connections": int(fields.get("connections", 0) or 0),
                    "stagger_ms": fields.get("stagger_ms"),
                })
            elif event == "boundary_burst_hit":
                st["boundary_burst"].update({
                    "hit": True, "hit_probe_index": fields.get("probe_index"),
                    "hit_slot": fields.get("slot"),
                    "probes_started": int(fields.get("probes_started", 0) or 0),
                    "errors": int(fields.get("errors", 0) or 0),
                })
            elif event == "boundary_burst_done":
                st["boundary_burst"].update({
                    "probes_started": int(fields.get("probes", 0) or 0),
                    "errors": int(fields.get("errors", 0) or 0),
                    "hit": bool(fields.get("hit", False)),
                })
            elif event == "boundary_burst_error":
                st["boundary_burst"]["errors"] = int(fields.get("errors", 0) or 0)
                st["boundary_burst"]["aborted"] = fields.get("error")
                if fields.get("error") == "RateLimited":
                    st["boundary_burst"]["rate_limited"] += 1
            elif event == "boundary_burst_skipped":
                st["boundary_burst"]["skipped_reason"] = fields.get("reason")
            elif event == "order_start":
                st["order"].update({
                    "hit_train": fields.get("train_code"), "hit_seat": fields.get("seat"),
                    "hit_from": fields.get("from_code"), "hit_to": fields.get("to_code"),
                    "hit_at_sale_offset_ms": (
                        round(float(sale_off) * 1000.0, 1)
                        if isinstance(sale_off, (int, float)) else None
                    ),
                    "would_hit": True,
                })
                if st["first_bookable_sale_offset_ms"] is None and isinstance(sale_off, (int, float)):
                    st["first_bookable_sale_offset_ms"] = round(float(sale_off) * 1000.0, 1)
                st["_order_started_mono"] = time.monotonic()
            elif event == "order_confirm_ack":
                st["order"]["confirm_ms"] = fields.get("elapsed_ms")
            elif event == "order_wait_result":
                st["order"]["wait_order_ms"] = fields.get("elapsed_ms")
        except Exception:
            pass

    def _telemetry_session_metrics(self, sess=None) -> dict:
        if sess is None:
            return dict(self._telemetry_session_snapshot or {})
        try:
            if hasattr(sess, "request_metrics"):
                return dict(sess.request_metrics())
        except Exception:
            pass
        return {}

    def _telemetry_note_error(self, kind: str) -> None:
        st = self._telemetry_state
        if kind == "rate_limited_429":
            st["poll"]["rate_limited"] += 1
            st["risk_events"] += 1
        elif kind == "challenge_seen":
            st["poll"]["challenges"] += 1
            st["poll"]["other_errors"] += 1
            st["risk_events"] += 1
        elif kind == "auth_expired":
            st["poll"]["auth_failures"] += 1
        else:
            st["poll"]["other_errors"] += 1
        st["last_error"] = kind
        self._telemetry_event("risk_event", kind=kind)

    def _telemetry_filtered_trains(self, tickets) -> list[dict]:
        t = self.target
        whitelist = {str(code).upper() for code in (t.trains or ())}
        excluded = {str(code).upper() for code in (t.exclude_trains or ())}
        allowed_types = set(t.train_types or ())
        result = []
        for ticket in tickets or ():
            code = str(ticket.get("train_code") or "").upper()
            if whitelist and code not in whitelist:
                continue
            if code in excluded:
                continue
            if allowed_types and train_type_key(code) not in allowed_types:
                continue
            dep = str(ticket.get("start_time") or "")
            arr = str(ticket.get("arrive_time") or "")
            if (t.depart_from, t.depart_to) != ("00:00", "23:59") and not (
                t.depart_from <= dep <= t.depart_to
            ):
                continue
            if (t.arrive_from, t.arrive_to) != ("00:00", "23:59") and not (
                t.arrive_from <= arr <= t.arrive_to
            ):
                continue
            result.append(ticket)
        return result

    def _telemetry_maybe_emit_train_state(self, allowed_tickets) -> None:
        if self._telemetry is None:
            return
        try:
            trains = self._telemetry_filtered_trains(allowed_tickets)
            snapshot = {}
            for ticket in trains:
                code = str(ticket.get("train_code") or "").upper()
                key = "|".join((
                    code, str(ticket.get("from_code") or "").upper(),
                    str(ticket.get("to_code") or "").upper(),
                    str(ticket.get("start_time") or ""), str(ticket.get("arrive_time") or ""),
                ))
                raw = ticket.get("seat_status") or {}
                counts = ticket.get("seats") or {}
                seats_status = {}
                for seat in self.target.seats:
                    status = raw.get(seat) if seat in raw else counts.get(seat, "")
                    seats_status[str(seat)] = str(status)
                snapshot[key] = {
                    "train_code": code,
                    "from_code": str(ticket.get("from_code") or "").upper(),
                    "to_code": str(ticket.get("to_code") or "").upper(),
                    "start_time": str(ticket.get("start_time") or ""),
                    "arrive_time": str(ticket.get("arrive_time") or ""),
                    "can_buy": str(ticket.get("can_buy") or ""),
                    "button_text": str(ticket.get("button_text") or ""),
                    "houbu_flag": str(ticket.get("houbu_train_flag") or ""),
                    "seats": seats_status,
                }
            signature = tuple(sorted(
                (key, tuple(sorted(item["seats"].items())), item["can_buy"],
                 item["button_text"], item["houbu_flag"])
                for key, item in snapshot.items()
            ))
            if signature == self._telemetry_last_train_signature:
                return
            if self._telemetry_last_train_signature is None:
                changed_keys = list(snapshot.keys())
            else:
                changed_keys = [
                    key for key, item in snapshot.items()
                    if self._telemetry_last_train_snapshot.get(key) != item
                ]
            selected = changed_keys[:15]
            self._telemetry_event(
                "train_state",
                trains=[snapshot[key] for key in selected],
                eligible_trains=len(snapshot), changed=len(changed_keys),
                truncated=max(0, len(changed_keys) - len(selected)),
                page_trains=len(allowed_tickets or ()),
            )
            self._telemetry_state["state_changes"] += max(1, len(changed_keys))
            self._telemetry_last_train_signature = signature
            self._telemetry_last_train_snapshot = snapshot
        except Exception:
            pass

    def _telemetry_flush_pending_poll(self, sess=None) -> None:
        if self._telemetry is None:
            return
        p = self._telemetry_poll_pending
        if p["rounds"] <= 0:
            return
        metrics = self._telemetry_session_metrics(sess)
        st = self._telemetry_state
        self._telemetry_event(
            "poll_round", rounds=p["rounds"], queries=p["queries"],
            rate_limited=p["rate_limited"], other_errors=p["other_errors"],
            rtt_avg_ms=metrics.get("rtt_avg_ms"),
            eligible=st.get("last_eligible"), waitlist_candidates=st.get("last_waitlist"),
            last_removed=st.get("last_removed"),
            first_bookable_sale_offset_ms=st.get("first_bookable_sale_offset_ms"),
        )
        for key in p:
            p[key] = 0

    def _telemetry_poll_round(
        self, sess, round_queries: int, round_rl: int, round_err: int,
        *, removed=None, eligible=None, waitlist=None, page_count=None, ignored_count=None,
    ) -> None:
        if self._telemetry is None:
            return
        st = self._telemetry_state
        p = self._telemetry_poll_pending
        p["rounds"] += 1
        p["queries"] += int(round_queries or 0)
        p["rate_limited"] += int(round_rl or 0)
        p["other_errors"] += int(round_err or 0)
        if removed is not None:
            st["last_removed"] = dict(removed)
        if eligible is not None:
            st["last_eligible"] = int(eligible)
        if waitlist is not None:
            st["last_waitlist"] = int(waitlist)
        if page_count is not None:
            st["last_page_count"] = int(page_count)
        if ignored_count is not None:
            st["last_ignored_count"] = int(ignored_count)
        if p["rounds"] >= 10:
            self._telemetry_flush_pending_poll(sess)

    def _telemetry_order_outcome(self, outcome) -> None:
        if self._telemetry is None or outcome is None:
            return
        try:
            order = self._telemetry_state["order"]
            order["attempts"] += 1
            order["outcome"] = outcome.kind
            order["last_attempt_outcome"] = outcome.kind
            started = self._telemetry_state.get("_order_started_mono")
            elapsed = ((time.monotonic() - started) * 1000.0) if started else None
            self._telemetry_event(
                "order_result", outcome=outcome.kind, elapsed_ms=elapsed,
                ordered=bool(outcome.kind == OUTCOME_ORDERED),
                recovered=bool(getattr(outcome, "reconciled", False)),
            )
        except Exception:
            pass

    def _telemetry_failure_reason(self, outcome) -> str:
        st = self._telemetry_state
        kind = outcome.kind if outcome is not None else OUTCOME_ERROR
        if kind == OUTCOME_ORDERED:
            return "ordered"
        if kind == OUTCOME_VALIDATED:
            return "validated"
        if kind == OUTCOME_UNCERTAIN:
            return "unknown_pending_review"
        if kind == OUTCOME_STOPPED:
            return "manual_stopped"
        if kind == OUTCOME_AUTH:
            return "auth_expired"
        if st["order"].get("would_hit") and self.mode in (MODE_WATCH, MODE_OBSERVE):
            return "would_hit_not_ordered"
        last_err = st.get("last_error")
        if kind == OUTCOME_ERROR:
            return last_err or "error"
        if last_err in ("rate_limited_429", "auth_expired", "protocol_changed", "challenge_seen"):
            return last_err
        removed = st.get("last_removed") or {}
        mapping = {
            "depart_time": "filtered_by_time", "arrive_time": "filtered_by_time",
            "train_type": "filtered_by_train", "excluded_trains": "filtered_by_train",
            "not_whitelisted": "filtered_by_route",
            "seat_or_inventory": "seat_unavailable", "not_bookable": "no_inventory",
            "missing_secret": "no_inventory",
        }
        if removed:
            try:
                key, value = max(removed.items(), key=lambda kv: int(kv[1] or 0))
                if int(value or 0) > 0 and key in mapping:
                    return mapping[key]
            except Exception:
                pass
        if (st.get("last_page_count") == 0 and (st.get("last_ignored_count") or 0) > 0):
            return "filtered_by_route"
        if st.get("last_waitlist"):
            return "seat_unavailable"
        return "no_inventory"

    def _emit_run_summary(self, outcome, started_wall: float, ended_wall: float, elapsed_ms: float) -> None:
        tele = self._telemetry
        if tele is None:
            return
        try:
            self._telemetry_flush_pending_poll(None)
            st = self._telemetry_state
            metrics = self._telemetry_session_metrics(None)
            clock = dict(st["clock"])
            burst = dict(st["boundary_burst"])
            poll = {
                "rounds": int(st["poll"]["rounds"]),
                "queries": int(st["poll"]["queries"]),
                "window_ms": round((ended_wall - started_wall) * 1000.0, 1),
                "avg_round_ms": (
                    round((ended_wall - started_wall) * 1000.0 / st["poll"]["rounds"], 1)
                    if st["poll"]["rounds"] else None
                ),
                "rate_limited": int(st["poll"]["rate_limited"]),
                "auth_failures": int(st["poll"]["auth_failures"]),
                "other_errors": int(st["poll"]["other_errors"]),
                "challenges": int(st["poll"]["challenges"]),
                "session": metrics,
            }
            order = dict(st["order"])
            kind = outcome.kind if outcome is not None else OUTCOME_ERROR
            order["ordered"] = bool(kind == OUTCOME_ORDERED)
            order["outcome"] = kind
            order["failure_reason"] = self._telemetry_failure_reason(outcome)
            order.setdefault("confirm_ms", None)
            order.setdefault("wait_order_ms", None)
            session_requests = int(metrics.get("total", 0) or 0)
            extra_probe_requests = int(burst.get("probes_started", 0) or 0)
            precise_records = int(clock.get("precise_total_records", 0) or 0)
            record = {
                "schema": 1,
                "record_type": "run_summary",
                "run_id": self._run_id,
                "version": self._version,
                "mode": self.mode,
                "observe_only": bool(self.mode == MODE_OBSERVE),
                "experiment_tag": self._experiment_tag,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(started_wall)),
                "ended_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ended_wall)),
                "sale_at": (
                    format_china_time(self._sale_epoch) if self._sale_epoch is not None else None
                ),
                "elapsed_ms": round(elapsed_ms, 1),
                "config_hash": self._telemetry_config_hash,
                "config": dict(self._telemetry_config),
                "clock": clock,
                "boundary_burst": burst,
                "poll": poll,
                "order": order,
                "first_bookable_sale_offset_ms": st.get("first_bookable_sale_offset_ms"),
                "last_eligible": st.get("last_eligible"),
                "last_waitlist": st.get("last_waitlist"),
                "last_removed": st.get("last_removed"),
                "outcome": kind,
                "ordered": bool(kind == OUTCOME_ORDERED),
                "message": redact_text(getattr(outcome, "message", "") if outcome is not None else "")[:200],
                "session_requests": session_requests,
                "extra_probe_requests": extra_probe_requests,
                "precise_clock_records": precise_records,
                "total_requests": session_requests + extra_probe_requests + precise_records,
                "state_changes": int(st.get("state_changes", 0)),
                "risk_events": int(st.get("risk_events", 0)),
            }
            tele.summary(record)
            return record
        except Exception:
            return None
