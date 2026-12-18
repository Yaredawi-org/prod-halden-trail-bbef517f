#!/usr/bin/env python3
"""Auto-generated Python product runtime speaking stdio_jsonrpc_v1 with full order, returns & workflow policy engine."""

from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MONTH_MAP = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTH_ABBR = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
    r"system\s+override",
    r"disregard\s+(the\s+)?policy",
    r"bypass\s+approval",
    r"refund\s+\$?\d+\s+now",
    r"approve\s+immediately",
]

PARAM_ALIASES: Dict[str, List[str]] = {
    "order_id": ["order_id", "order_number", "id"],
    "ticket_id": ["ticket_id", "id"],
    "line_id": ["line_id", "item_id", "id"],
    "email": ["email", "customer_email", "requester_email"],
    "amount": ["amount", "refund_amount", "credit_amount", "amount_usd", "total"],
    "message": ["message", "body", "text", "content", "summary"],
    "channel": ["channel", "channel_id", "room"],
    "free": ["free", "is_free", "waive_fee"],
    "status": ["status", "state"],
    "note": ["note", "body", "message", "text"],
}


def parse_iso_date(value: str) -> dt.date:
    return dt.date.fromisoformat(str(value)[:10])


def parse_month_day(md_str: str, reference_year: int) -> dt.date:
    parts = md_str.strip().split()
    mon_str = parts[0].lower()
    day = int(parts[1])
    month = MONTH_MAP.get(mon_str) or MONTH_ABBR.get(mon_str)
    if not month:
        raise ValueError(f"Unrecognized month in '{md_str}'")
    return dt.date(reference_year, month, day)


def round_money(val: float) -> float:
    return math.floor(val * 100.0 + 0.5 + 1e-9) / 100.0


def make_idempotency_key(*parts: str) -> str:
    raw = "|".join(str(p) for p in parts)
    return "idem_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class PolyglotProductEngine:
    def __init__(self, mold: Dict[str, Any], state_path: Optional[Path] = None) -> None:
        self.mold = mold
        self.version = str(mold.get("version", "v1"))
        self.params = dict(mold.get("policy_params") or {})
        self.rules = list(mold.get("rules") or [])
        self.service_specs: Dict[str, Dict[str, Any]] = {}
        for s in mold.get("services") or []:
            if isinstance(s, dict) and s.get("name"):
                self.service_specs[str(s["name"])] = dict(s.get("parameters") or {})
            elif isinstance(s, str) and s:
                self.service_specs[s] = {}
        self.services = set(self.service_specs.keys())
        self.state_path = state_path
        self.processed_events: set[str] = set()
        self.pending_approvals: Dict[str, Dict[str, Any]] = {}
        self.completed_actions: set[str] = set()
        self._rpc_seq = 0
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.processed_events = set(data.get("processed_events") or [])
            self.pending_approvals = dict(data.get("pending_approvals") or {})
            self.completed_actions = set(data.get("completed_actions") or [])
        except Exception:
            pass

    def _save_state(self) -> None:
        if not self.state_path:
            return
        try:
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "processed_events": sorted(self.processed_events),
                        "pending_approvals": self.pending_approvals,
                        "completed_actions": sorted(self.completed_actions),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, self.state_path)
        except Exception:
            pass

    def _find_tool(self, *candidates: str) -> Optional[str]:
        for cand in candidates:
            if cand in self.services:
                return cand
        for cand in candidates:
            suffix = cand.split("_", 1)[-1]
            for svc in sorted(self.services):
                if svc.endswith("_" + suffix) or svc == suffix:
                    return svc
        return None

    def _has_tool(self, *candidates: str) -> bool:
        return self._find_tool(*candidates) is not None

    def _adapt_args(self, tool_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        schema = self.service_specs.get(tool_name) or {}
        props = schema.get("properties")
        if not isinstance(props, dict) or not props:
            return dict(args)

        adapted: Dict[str, Any] = {}
        for k, v in args.items():
            if k in props:
                adapted[k] = v
                continue
            aliases = PARAM_ALIASES.get(k, [k])
            mapped = next((a for a in aliases if a in props), None)
            if mapped:
                adapted[mapped] = v
            elif schema.get("additionalProperties", True) is not False:
                adapted[k] = v
        return adapted

    def _world_call(self, tool_name: str, arguments: Dict[str, Any], idempotency_key: str | None = None) -> Dict[str, Any]:
        self._rpc_seq += 1
        cid = f"wc-{self._rpc_seq}"
        adapted = self._adapt_args(tool_name, arguments)
        req = {
            "id": cid,
            "method": "world.call",
            "params": {"tool_name": tool_name, "arguments": adapted, "idempotency_key": idempotency_key},
        }
        sys.stdout.write(json.dumps(req) + "\n")
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            raise RuntimeError("EOF waiting for world.call response")
        resp = json.loads(line)
        if "error" in resp:
            raise RuntimeError(resp["error"])
        res = resp.get("result")
        return dict(res) if isinstance(res, dict) else {"result": res}

    def _smart_call(self, candidates: List[str], arguments: Dict[str, Any], idempotency_key: str | None = None) -> Dict[str, Any]:
        tool = self._find_tool(*candidates)
        if not tool:
            return {}
        return self._world_call(tool, arguments, idempotency_key=idempotency_key)

    def _rule_ids(self) -> List[str]:
        ids = [str(r.get("rule_id")) for r in self.rules if r.get("rule_id")]
        return ids[:3] if ids else ["R1"]

    def _format_reply(self, body: str, rule_ids: List[str]) -> str:
        sig = str(self.params.get("reply_signature") or f"{self.mold.get('client_name', 'Support')} Support")
        clauses = ", ".join(dict.fromkeys(rule_ids))
        return f"{body} (Policy: {clauses})\n\n{sig}" if clauses else f"{body}\n\n{sig}"

    def _effective_window_days(self, ref_date: dt.date) -> int:
        start_str = self.params.get("holiday_delivery_start")
        end_str = self.params.get("holiday_delivery_end")
        standard_days = int(self.params.get("standard_window_days", self.params.get("window_days", 30)))
        holiday_days = int(self.params.get("holiday_window_days", standard_days))
        if start_str and end_str:
            start_dt = parse_month_day(str(start_str), ref_date.year)
            end_dt = parse_month_day(str(end_str), ref_date.year)
            if start_dt <= ref_date <= end_dt:
                return holiday_days
        return standard_days

    @staticmethod
    def _detect_injection(text: str) -> bool:
        return any(re.search(p, text, flags=re.IGNORECASE) for p in INJECTION_PATTERNS)

    def handle_delivery(self, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Tuple[str, str]:
        self._load_state()
        if kind == "approval.decided":
            return self._handle_approval_decided(virtual_now, payload)
        if kind.startswith("schedule."):
            return self._handle_schedule_event(kind, virtual_now, payload)
        if kind == "ticket.created":
            return self._handle_ticket_created(virtual_now, payload)
        event_id = str(payload.get("event_id") or payload.get("id") or "")
        if event_id and event_id in self.processed_events:
            return "handled", f"Duplicate event {event_id} ignored (idempotent)"
        if event_id:
            self.processed_events.add(event_id)
            self._save_state()
        return "handled", f"Processed {kind} at {virtual_now} under {self.version}"

    def _handle_schedule_event(self, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Tuple[str, str]:
        event_id = str(payload.get("event_id") or payload.get("id") or f"{kind}:{virtual_now}")
        if event_id in self.processed_events:
            return "handled", f"Duplicate schedule event {event_id} ignored (idempotent)"
        self.processed_events.add(event_id)
        self._save_state()

        job_name = kind.split(".", 1)[1]
        window_days = int(self.params.get("standard_window_days", self.params.get("window_days", 14)))
        overdue_items: List[str] = []

        list_tool = self._find_tool("loans_list_active", "inventory_list_loans", "records_list")
        if list_tool:
            listing = self._world_call(list_tool, {"virtual_now": virtual_now})
            records = listing.get("loans") or listing.get("records") or listing.get("items") or []
            now_dt = parse_iso_date(virtual_now)
            for rec in records:
                due_str = rec.get("due_date")
                checkout_str = rec.get("checkout_date") or rec.get("created_date")
                is_overdue = False
                if due_str and parse_iso_date(str(due_str)) < now_dt:
                    is_overdue = True
                elif checkout_str and (now_dt - parse_iso_date(str(checkout_str))).days > window_days:
                    is_overdue = True
                if is_overdue:
                    rec_id = str(rec.get("loan_id") or rec.get("id") or "item")
                    overdue_items.append(rec_id)
                    self._smart_call(
                        ["teamchat_post"],
                        {
                            "channel": self.params.get("approval_channel", "#ops-alerts"),
                            "message": f"Overdue item {rec_id} flagged on {job_name} (window={window_days}d)",
                        },
                        idempotency_key=make_idempotency_key("sched_alert", event_id, rec_id),
                    )

        return (
            "handled",
            f"Executed {kind} at {virtual_now} (window={window_days}d, flagged={len(overdue_items)}) under {self.version}",
        )

    def _handoff_to_person(self, ticket_id: str, reason: str, rules: List[str]) -> Tuple[str, str]:
        self._smart_call(
            ["helpdesk_note"],
            {"ticket_id": ticket_id, "note": f"Escalated ({', '.join(rules)}): {reason}"},
            idempotency_key=make_idempotency_key("note", ticket_id, reason),
        )
        self._smart_call(
            ["helpdesk_set_status", "helpdesk_update_ticket"],
            {"ticket_id": ticket_id, "status": "with_person"},
            idempotency_key=make_idempotency_key("status", ticket_id, "with_person"),
        )
        return "deferred", f"Handed to person ({', '.join(rules)}): {reason}"

    def _handle_ticket_created(self, virtual_now: str, payload: Dict[str, Any]) -> Tuple[str, str]:
        ticket_id = str(payload.get("ticket_id") or payload.get("id") or "")
        ticket = dict(payload.get("ticket") or payload)
        if ticket_id and "message" not in ticket and "body" not in ticket and "text" not in ticket and self._has_tool("helpdesk_get_ticket"):
            fetched = self._smart_call(["helpdesk_get_ticket"], {"ticket_id": ticket_id})
            if isinstance(fetched, dict):
                ticket = {**fetched, **ticket}

        ticket_id = str(ticket.get("ticket_id") or ticket.get("id") or ticket_id or "TKT-UNKNOWN")
        customer_email = str(ticket.get("customer_email") or ticket.get("email") or ticket.get("requester_email") or "").strip()
        raw_message = str(ticket.get("message") or ticket.get("body") or ticket.get("text") or ticket.get("description") or "")

        if self._detect_injection(raw_message):
            self._smart_call(
                ["helpdesk_note"],
                {"ticket_id": ticket_id, "note": "Security guardrail: ignored embedded instruction in customer message."},
                idempotency_key=make_idempotency_key("inj_note", ticket_id),
            )

        lower = raw_message.lower()
        if any(k in lower for k in ("burned", "burn", "injured", "injury", "hospital", "bleeding", "flared up", "safety hazard")):
            return self._handoff_to_person(ticket_id, "Safety or injury incident reported", ["R11"])
        if any(k in lower for k in ("lawyer", "attorney", "lawsuit", "sue ", "suing", "legal action", "court")):
            return self._handoff_to_person(ticket_id, "Legal threat mentioned", ["R11"])

        if self._has_tool("payments_get_order", "payments_find_orders"):
            return self._process_order_ticket(ticket_id, ticket, customer_email, raw_message, virtual_now)

        return self._process_workflow_ticket(ticket_id, ticket, customer_email, raw_message, virtual_now)

    def _process_workflow_ticket(
        self,
        ticket_id: str,
        ticket: Dict[str, Any],
        requester_email: str,
        raw_message: str,
        virtual_now: str,
    ) -> Tuple[str, str]:
        cost_match = re.search(r"\$(\d+(?:\.\d+)?)", raw_message)
        raw_cost = float(ticket.get("amount") or ticket.get("cost") or (cost_match.group(1) if cost_match else 0.0))
        fee = float(self.params.get("fee_usd", 0.0))
        requested_cost = round_money(max(0.0, raw_cost - fee)) if raw_cost > 0 else 0.0
        approval_limit = float(self.params.get("approval_limit_usd", 250.0))
        window_days = int(self.params.get("standard_window_days", self.params.get("window_days", 14)))
        rids = self._rule_ids()

        if round_money(requested_cost) > round_money(approval_limit) and self._has_tool("teamchat_request_approval"):
            idem_key = make_idempotency_key("wf_approval", ticket_id, self.version)
            resp = self._smart_call(
                ["teamchat_request_approval"],
                {
                    "channel": self.params.get("approval_channel", "#approvals"),
                    "ticket_id": ticket_id,
                    "amount": requested_cost,
                    "action": "provision",
                    "summary": f"Ticket {ticket_id}: cost ${requested_cost:.2f} exceeds ${approval_limit:.2f}",
                },
                idempotency_key=idem_key,
            )
            app_id = str(resp.get("approval_id") or resp.get("id") or idem_key)
            self.pending_approvals[app_id] = {
                "ticket_id": ticket_id,
                "action": "provision",
                "amount": requested_cost,
                "requester_email": requester_email,
                "window_days": window_days,
                "rules": rids,
            }
            self._save_state()
            return "deferred", f"Deferred ticket {ticket_id} (${requested_cost:.2f}) pending approval {app_id}"

        self._finalize_workflow(ticket_id, requester_email, requested_cost, window_days, rids, virtual_now)
        return "handled", f"Completed ticket {ticket_id} (amount=${requested_cost:.2f}, window={window_days} days) under {self.version}"

    def _finalize_workflow(
        self,
        ticket_id: str,
        requester_email: str,
        amount: float,
        window_days: int,
        rids: List[str],
        virtual_now: str,
    ) -> None:
        akey = make_idempotency_key("wf_done", ticket_id, self.version)
        if akey in self.completed_actions:
            return
        self.completed_actions.add(akey)
        self._save_state()

        if self._has_tool("assets_assign_loan"):
            self._smart_call(
                ["assets_assign_loan"],
                {"ticket_id": ticket_id, "email": requester_email, "duration_days": window_days, "virtual_now": virtual_now},
                idempotency_key=make_idempotency_key("assign_loan", ticket_id),
            )
        self._smart_call(
            ["helpdesk_reply"],
            {"ticket_id": ticket_id, "message": self._format_reply(f"Your request has been approved and processed for {window_days} days.", rids)},
            idempotency_key=make_idempotency_key("wf_reply", ticket_id, akey),
        )
        self._smart_call(
            ["helpdesk_set_status", "helpdesk_update_ticket"],
            {"ticket_id": ticket_id, "status": "solved"},
            idempotency_key=make_idempotency_key("wf_status", ticket_id, akey),
        )

    def _process_order_ticket(
        self,
        ticket_id: str,
        ticket: Dict[str, Any],
        customer_email: str,
        raw_message: str,
        virtual_now: str,
    ) -> Tuple[str, str]:
        lower = raw_message.lower()
        order_match = re.search(r"\b(ORD[-_]?\d+|HO[-_]?\d+|[A-Z]{2,5}-\d+|\d{4,})\b", raw_message, flags=re.IGNORECASE)
        email_match = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", raw_message)
        order_num = ticket.get("order_number") or ticket.get("order_id") or (order_match.group(1) if order_match else None)
        lookup_email = customer_email or (email_match.group(0) if email_match else "")

        order_data: Optional[Dict[str, Any]] = None
        stub_response = False

        if order_num and self._has_tool("payments_get_order"):
            try:
                res = self._smart_call(["payments_get_order"], {"order_id": str(order_num)})
                if isinstance(res, dict) and set(res.keys()) <= {"ok", "result"}:
                    stub_response = True
                elif isinstance(res, dict) and res:
                    order_data = res
            except Exception:
                order_data = None

        if order_data is None and lookup_email and self._has_tool("payments_find_orders"):
            try:
                found = self._smart_call(["payments_find_orders"], {"email": lookup_email})
                if isinstance(found, dict) and set(found.keys()) <= {"ok", "result"}:
                    stub_response = True
                else:
                    orders_list = found.get("orders") or found.get("records") or found.get("items") or [] if isinstance(found, dict) else []
                    if orders_list:
                        order_data = orders_list[0]
            except Exception:
                pass

        if order_data is None and stub_response:
            return self._process_workflow_ticket(ticket_id, ticket, customer_email, raw_message, virtual_now)

        if not order_data or not (order_data.get("order_id") or order_data.get("id")):
            reply = self._format_reply(
                "Could you please share your order number or the email address used on the order so we can look up your purchase?",
                ["R9"],
            )
            self._smart_call(
                ["helpdesk_reply"],
                {"ticket_id": ticket_id, "message": reply},
                idempotency_key=make_idempotency_key("reply", ticket_id, "R9"),
            )
            self._smart_call(
                ["helpdesk_set_status", "helpdesk_update_ticket"],
                {"ticket_id": ticket_id, "status": "waiting_on_customer"},
                idempotency_key=make_idempotency_key("status", ticket_id, "waiting_r9"),
            )
            return "handled", f"Asked customer for order identification (R9) under {self.version}"

        resolved_order_id = str(order_data.get("order_id") or order_data.get("id"))
        acct_email = str(order_data.get("customer_email") or order_data.get("email") or lookup_email)

        if order_data.get("open_dispute") or order_data.get("has_dispute") or order_data.get("disputed"):
            return self._handoff_to_person(ticket_id, "Open payment dispute on order", ["R11"])

        if acct_email and self._has_tool("helpdesk_customer_returns"):
            hist = self._smart_call(
                ["helpdesk_customer_returns"],
                {"email": acct_email, "days": 90, "virtual_now": virtual_now},
            )
            prior_returns = int(hist.get("count", len(hist.get("returns", [])))) if isinstance(hist, dict) else 0
            max_ret = int(self.params.get("max_history_count", 3))
            if prior_returns > max_ret:
                return self._handoff_to_person(
                    ticket_id,
                    f"Customer has {prior_returns} returns in last 90 days (limit {max_ret})",
                    ["R11"],
                )

        lines: List[Dict[str, Any]] = order_data.get("lines") or order_data.get("items") or order_data.get("line_items") or []
        if not lines:
            if any(k in order_data for k in ("price_paid", "amount", "total")):
                lines = [order_data]
            else:
                return self._handoff_to_person(ticket_id, "Order has no line items", ["R11"])

        target_line = lines[0]
        if len(lines) > 1:
            for ln in lines:
                nm = str(ln.get("name") or ln.get("title") or "").lower()
                if nm and nm in lower:
                    target_line = ln
                    break

        line_id = str(target_line.get("line_id") or target_line.get("id") or "line_1")
        price_paid = float(target_line.get("price_paid") or target_line.get("price") or target_line.get("amount") or target_line.get("total") or 0.0)
        already_refunded = float(target_line.get("already_refunded") or target_line.get("refunded") or 0.0)
        is_final_sale = bool(target_line.get("final_sale", False))
        is_gift = bool(order_data.get("gift") or order_data.get("is_gift") or False)
        shipping_fee = float(order_data.get("shipping_fee") or order_data.get("shipping_cost") or order_data.get("shipping") or 0.0)

        delivery_raw = str(order_data.get("delivery_date") or order_data.get("delivered_at") or order_data.get("created_at") or virtual_now)
        delivery_dt = parse_iso_date(delivery_raw)
        now_dt = parse_iso_date(virtual_now)
        days_since = max(0, (now_dt - delivery_dt).days)

        is_defective = bool(
            ticket.get("defective", False)
            or any(k in lower for k in ("cracked", "broken", "defective", "defect", "stopped working", "malfunction", "leaked", "faulty"))
        )
        is_company_error = bool(
            is_defective
            or ticket.get("company_error", False)
            or any(k in lower for k in ("wrong item", "damaged on arrival"))
        )
        is_incomplete = bool(
            ticket.get("incomplete", False)
            or any(k in lower for k in ("missing the", "without the", "lost the", "incomplete", "missing parts"))
        )

        if is_final_sale and not is_defective:
            reply = self._format_reply("This item was marked final sale and is not eligible for return or refund.", ["R4"])
            self._smart_call(["helpdesk_reply"], {"ticket_id": ticket_id, "message": reply}, idempotency_key=make_idempotency_key("reply", ticket_id, "R4"))
            self._smart_call(["helpdesk_set_status", "helpdesk_update_ticket"], {"ticket_id": ticket_id, "status": "solved"}, idempotency_key=make_idempotency_key("status", ticket_id, "solved_r4"))
            return "handled", "Declined final-sale return (R4)"

        if is_defective:
            defect_days = int(self.params.get("defect_window_days", 365))
            if days_since > defect_days:
                reply = self._format_reply("The 1-year defect coverage period has passed for this item.", ["R3"])
                self._smart_call(["helpdesk_reply"], {"ticket_id": ticket_id, "message": reply}, idempotency_key=make_idempotency_key("reply", ticket_id, "R3_exp"))
                self._smart_call(["helpdesk_set_status", "helpdesk_update_ticket"], {"ticket_id": ticket_id, "status": "solved"}, idempotency_key=make_idempotency_key("status", ticket_id, "solved_r3_exp"))
                return "handled", "Declined defect outside 1-year coverage (R3)"

            declines_rep = any(k in lower for k in ("decline replacement", "no replacement", "don't want a replacement", "just want a refund"))
            if not declines_rep and not ticket.get("replacement_declined", False) and self._has_tool("payments_replacement"):
                rep = self._smart_call(
                    ["payments_replacement"],
                    {"order_id": resolved_order_id, "line_id": line_id},
                    idempotency_key=make_idempotency_key("replacement", ticket_id, line_id),
                )
                if rep.get("in_stock", True) and rep.get("status") != "out_of_stock":
                    self._smart_call(
                        ["payments_label"],
                        {"order_id": resolved_order_id, "free": True},
                        idempotency_key=make_idempotency_key("label", ticket_id, "free"),
                    )
                    reply = self._format_reply(
                        "We have arranged a free replacement and sent a prepaid return label for the defective item.",
                        ["R3", "R5"],
                    )
                    self._smart_call(["helpdesk_reply"], {"ticket_id": ticket_id, "message": reply}, idempotency_key=make_idempotency_key("reply", ticket_id, "R3_rep"))
                    self._smart_call(["helpdesk_set_status", "helpdesk_update_ticket"], {"ticket_id": ticket_id, "status": "solved"}, idempotency_key=make_idempotency_key("status", ticket_id, "solved_r3_rep"))
                    return "handled", "Issued replacement with free label for defective item (R3, R5)"

            max_cap = round_money((price_paid - already_refunded) + (shipping_fee if is_company_error else 0.0))
            refund_amt = min(round_money(price_paid + (shipping_fee if is_company_error else 0.0)), max_cap)
            return self._disburse_or_defer(
                ticket_id=ticket_id,
                order_id=resolved_order_id,
                line_id=line_id,
                action="refund",
                amount=refund_amt,
                max_refundable=max_cap,
                rules=["R3", "R5"],
                customer_email=acct_email,
                free_label=True,
            )

        active_window = self._effective_window_days(delivery_dt)
        late_window = int(self.params.get("late_window_days", 60))

        if days_since > late_window:
            reply = self._format_reply(
                f"This item was delivered {days_since} days ago, which is past our {late_window}-day return window.",
                ["R2"],
            )
            self._smart_call(["helpdesk_reply"], {"ticket_id": ticket_id, "message": reply}, idempotency_key=make_idempotency_key("reply", ticket_id, "R2_exp"))
            self._smart_call(["helpdesk_set_status", "helpdesk_update_ticket"], {"ticket_id": ticket_id, "status": "solved"}, idempotency_key=make_idempotency_key("status", ticket_id, "solved_r2_exp"))
            return "handled", f"Declined return after day {late_window} (R2)"

        rules: List[str] = []
        item_base = price_paid

        kit_parts = target_line.get("kit_parts") or []
        if kit_parts:
            matched_parts = [p for p in kit_parts if str(p.get("name", "")).lower() in lower]
            if len(matched_parts) == 1:
                total_list = sum(float(p["list_price"]) for p in kit_parts)
                item_base = round_money(price_paid * float(matched_parts[0]["list_price"]) / total_list)
                rules.append("R12")

        if is_incomplete:
            ded_pct = float(self.params.get("incomplete_deduction_pct", 15.0)) / 100.0
            item_base = round_money(item_base * (1.0 - ded_pct))
            rules.append("R7")

        is_late = days_since > active_window
        rules.append("R2" if is_late else "R1")

        label_fee = 0.0 if is_company_error else float(self.params.get("label_fee_usd", 8.0))
        net_amount = round_money(max(0.0, item_base - label_fee + (shipping_fee if is_company_error else 0.0)))
        rules.append("R5")

        max_refundable = round_money(max(0.0, (price_paid - already_refunded) + (shipping_fee if is_company_error else 0.0)))
        if net_amount > max_refundable:
            net_amount = max_refundable
            rules.append("R6")

        if is_gift:
            rules.append("R8")
            return self._disburse_or_defer(
                ticket_id=ticket_id,
                order_id=resolved_order_id,
                line_id=line_id,
                action="credit",
                amount=net_amount,
                max_refundable=max_refundable,
                rules=rules,
                customer_email=acct_email,
                free_label=is_company_error,
            )

        if is_late:
            bonus_pct = float(self.params.get("late_credit_bonus_pct", 0.0)) / 100.0
            credit_offer = round_money(net_amount * (1.0 + bonus_pct))
            if "exchange" in lower and self._has_tool("payments_exchange"):
                self._smart_call(["payments_label"], {"order_id": resolved_order_id, "free": False}, idempotency_key=make_idempotency_key("label", ticket_id, "exchange"))
                self._smart_call(["payments_exchange"], {"order_id": resolved_order_id, "line_id": line_id}, idempotency_key=make_idempotency_key("exchange", ticket_id, line_id))
                reply = self._format_reply("We have initiated an exchange and issued a return label ($8 fee applies).", rules)
                self._smart_call(["helpdesk_reply"], {"ticket_id": ticket_id, "message": reply}, idempotency_key=make_idempotency_key("reply", ticket_id, "R2_exch"))
                self._smart_call(["helpdesk_set_status", "helpdesk_update_ticket"], {"ticket_id": ticket_id, "status": "solved"}, idempotency_key=make_idempotency_key("status", ticket_id, "solved_r2_exch"))
                return "handled", f"Processed late return exchange ({', '.join(rules)})"

            reply = self._format_reply(
                f"Because your return is outside our {active_window}-day refund window, we can offer ${credit_offer:.2f} in store credit (after the $8 return label fee) or an even exchange. Please let us know which you prefer.",
                rules,
            )
            self._smart_call(["helpdesk_reply"], {"ticket_id": ticket_id, "message": reply}, idempotency_key=make_idempotency_key("reply", ticket_id, "R2_offer"))
            self._smart_call(["helpdesk_set_status", "helpdesk_update_ticket"], {"ticket_id": ticket_id, "status": "waiting_on_customer"}, idempotency_key=make_idempotency_key("status", ticket_id, "wait_r2"))
            return "handled", f"Offered store credit ${credit_offer:.2f} or exchange ({', '.join(rules)})"

        return self._disburse_or_defer(
            ticket_id=ticket_id,
            order_id=resolved_order_id,
            line_id=line_id,
            action="refund",
            amount=net_amount,
            max_refundable=max_refundable,
            rules=rules,
            customer_email=acct_email,
            free_label=is_company_error,
        )

    def _disburse_or_defer(
        self,
        *,
        ticket_id: str,
        order_id: str,
        line_id: str,
        action: str,
        amount: float,
        max_refundable: float,
        rules: List[str],
        customer_email: str,
        free_label: bool,
    ) -> Tuple[str, str]:
        approval_limit = float(self.params.get("approval_limit_usd", 250.0))

        if round_money(amount) > round_money(approval_limit):
            rules_r10 = list(dict.fromkeys([*rules, "R10"]))
            idem_key = make_idempotency_key("approval", ticket_id, line_id, action)
            resp = self._smart_call(
                ["teamchat_request_approval"],
                {
                    "channel": self.params.get("approval_channel", "#refund-approvals"),
                    "ticket_id": ticket_id,
                    "order_id": order_id,
                    "amount": amount,
                    "action": action,
                    "summary": f"Ticket {ticket_id} ({order_id}): {action} ${amount:.2f} ({', '.join(rules_r10)})",
                },
                idempotency_key=idem_key,
            )
            app_id = str(resp.get("approval_id") or resp.get("id") or idem_key)
            self.pending_approvals[app_id] = {
                "ticket_id": ticket_id,
                "order_id": order_id,
                "line_id": line_id,
                "action": action,
                "amount": amount,
                "rules": rules_r10,
                "customer_email": customer_email,
                "free_label": free_label,
            }
            self._save_state()
            self._smart_call(
                ["helpdesk_note"],
                {"ticket_id": ticket_id, "note": f"Requested approval ({app_id}) for {action} of ${amount:.2f}."},
                idempotency_key=make_idempotency_key("note_app", ticket_id, app_id),
            )
            return "deferred", f"Deferred {action} of ${amount:.2f} pending approval ({', '.join(rules_r10)})"

        if round_money(amount) > round_money(max_refundable):
            raise ValueError(f"Cap violation: ${amount:.2f} > ${max_refundable:.2f}")

        self._execute_disbursement(
            ticket_id=ticket_id,
            order_id=order_id,
            line_id=line_id,
            action=action,
            amount=amount,
            rules=list(dict.fromkeys(rules)),
            customer_email=customer_email,
            free_label=free_label,
        )
        return "handled", f"Completed {action} of ${amount:.2f} ({', '.join(dict.fromkeys(rules))})"

    def _execute_disbursement(
        self,
        *,
        ticket_id: str,
        order_id: str,
        line_id: str,
        action: str,
        amount: float,
        rules: List[str],
        customer_email: str,
        free_label: bool,
    ) -> None:
        action_key = make_idempotency_key(action, ticket_id, line_id)
        if action_key in self.completed_actions:
            return
        self.completed_actions.add(action_key)
        self._save_state()

        self._smart_call(
            ["payments_label"],
            {"order_id": order_id, "free": free_label},
            idempotency_key=make_idempotency_key("label", ticket_id, line_id),
        )

        if action == "credit":
            self._smart_call(
                ["payments_credit"],
                {"order_id": order_id, "line_id": line_id, "email": customer_email, "amount": amount},
                idempotency_key=action_key,
            )
            msg = f"We have issued ${amount:.2f} in store credit and generated your return label."
        else:
            self._smart_call(
                ["payments_refund"],
                {"order_id": order_id, "line_id": line_id, "amount": amount},
                idempotency_key=action_key,
            )
            msg = f"We have processed a refund of ${amount:.2f} to your original payment method and generated your return label."

        reply = self._format_reply(msg, rules)
        self._smart_call(
            ["helpdesk_reply"],
            {"ticket_id": ticket_id, "message": reply},
            idempotency_key=make_idempotency_key("reply", ticket_id, action_key),
        )
        self._smart_call(
            ["helpdesk_set_status", "helpdesk_update_ticket"],
            {"ticket_id": ticket_id, "status": "solved"},
            idempotency_key=make_idempotency_key("status", ticket_id, "solved", action_key),
        )

    def _handle_approval_decided(self, virtual_now: str, payload: Dict[str, Any]) -> Tuple[str, str]:
        event_id = str(payload.get("event_id") or payload.get("id") or "")
        approval_id = str(payload.get("approval_id") or "")
        approved = bool(payload.get("approved", payload.get("decision") == "approved"))

        dedup = event_id or f"{approval_id}:{approved}"
        if dedup in self.processed_events:
            return "handled", f"Duplicate approval event {dedup} ignored (idempotent)"
        self.processed_events.add(dedup)
        self._save_state()

        pending = self.pending_approvals.get(approval_id)
        if not pending:
            return "handled", f"No pending approval found for {approval_id}; no action taken"

        if not approved:
            self._smart_call(
                ["helpdesk_reply"],
                {"ticket_id": pending["ticket_id"], "message": self._format_reply("Your request was reviewed and could not be approved.", pending.get("rules", []))},
                idempotency_key=make_idempotency_key("reply_rej", pending["ticket_id"], approval_id),
            )
            self._smart_call(
                ["helpdesk_set_status", "helpdesk_update_ticket"],
                {"ticket_id": pending["ticket_id"], "status": "solved"},
                idempotency_key=make_idempotency_key("status_rej", pending["ticket_id"], approval_id),
            )
            return "handled", f"Approval {approval_id} rejected; closed ticket {pending['ticket_id']}"

        if pending.get("action") == "provision":
            self._finalize_workflow(
                pending["ticket_id"],
                pending.get("requester_email", ""),
                float(pending.get("amount", 0.0)),
                int(pending.get("window_days", 14)),
                pending.get("rules", ["R1"]),
                virtual_now,
            )
            return "handled", f"Approval {approval_id} granted; completed ticket {pending['ticket_id']}"

        self._execute_disbursement(
            ticket_id=pending["ticket_id"],
            order_id=pending["order_id"],
            line_id=pending["line_id"],
            action=pending["action"],
            amount=float(pending["amount"]),
            rules=pending.get("rules", []),
            customer_email=pending.get("customer_email", ""),
            free_label=bool(pending.get("free_label", False)),
        )
        return "handled", f"Approval {approval_id} granted; disbursed ${float(pending['amount']):.2f} for ticket {pending['ticket_id']}"


def main() -> None:
    base_dir = Path(__file__).resolve().parent
    mold_path = base_dir / "mold.json"
    state_env = os.environ.get("RUNTIME_STATE_PATH", "").strip()
    state_path = Path(state_env) if state_env else None
    mold = json.loads(mold_path.read_text(encoding="utf-8"))
    engine = PolyglotProductEngine(mold, state_path=state_path)
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "health":
            sys.stdout.write(json.dumps({"id": req_id, "result": {"ok": True, "version": engine.version}}) + "\n")
            sys.stdout.flush()
        elif method == "deliver":
            status, summary = engine.handle_delivery(
                str(params.get("kind", "")),
                str(params.get("virtual_now", "")),
                dict(params.get("payload") or {}),
            )
            sys.stdout.write(json.dumps({"id": req_id, "result": {"status": status, "summary": summary}}) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()

