import sys
import json
import os
import hashlib
import threading
from datetime import datetime, timedelta
from pathlib import Path

STATE_LOCK = threading.Lock()


def load_mold():
    mold_path = Path(__file__).parent / "mold.json"
    with open(mold_path, 'r') as f:
        return json.load(f)


def load_state():
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    if state_path and os.path.exists(state_path):
        with open(state_path, 'r') as f:
            return json.load(f)
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state):
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    if state_path:
        tmp_path = state_path + ".tmp"
        with open(tmp_path, 'w') as f:
            json.dump(state, f)
        os.rename(tmp_path, state_path)


def make_idempotency_key(*parts):
    s = "|".join(str(p) for p in parts)
    return hashlib.sha256(s.encode()).hexdigest()[:64]


def parse_iso(dt_str):
    return datetime.fromisoformat(dt_str.replace('Z', '+00:00'))


def days_between(start_str, end_str):
    start = parse_iso(start_str)
    end = parse_iso(end_str)
    return (end - start).days


def call_world(tool_name, arguments, idempotency_key=None):
    cid = make_idempotency_key("call", tool_name, json.dumps(arguments, sort_keys=True))
    msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments}}
    if idempotency_key:
        msg["params"]["idempotency_key"] = idempotency_key
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {"error": "no response"}
    resp = json.loads(line)
    if "error" in resp:
        return {"error": resp["error"]}
    return resp.get("result", {})


def handle_ticket_created(payload, mold, state, virtual_now):
    ticket_id = payload.get("ticket_id")
    subject = payload.get("subject", "")
    description = payload.get("description", "")
    requester = payload.get("requester", "")
    category = payload.get("category", "")
    amount = payload.get("amount")
    product_category = payload.get("product_category", "")
    purchase_date = payload.get("purchase_date")
    
    if not ticket_id:
        return {"status": "rejected", "summary": f"Missing ticket_id (v1)"}
    
    event_key = f"ticket:{ticket_id}"
    if event_key in state["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate ticket {ticket_id} ignored (R4, v1)"}
    
    subject_lower = subject.lower()
    desc_lower = description.lower()
    
    # Refund request detection
    if "refund" in subject_lower or "refund" in desc_lower:
        return handle_refund_request(ticket_id, payload, mold, state, virtual_now)
    
    # Hardware purchase detection
    if "hardware" in subject_lower or "laptop" in subject_lower or "monitor" in subject_lower or "equipment" in subject_lower:
        return handle_hardware_request(ticket_id, payload, mold, state, virtual_now)
    
    # Loan request detection
    if "loan" in subject_lower or "borrow" in subject_lower:
        return handle_loan_request(ticket_id, payload, mold, state, virtual_now)
    
    # Default: acknowledge
    call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Received your request. Category: {category}. {mold['policy_params'].get('reply_signature', '')}"})
    call_world("helpdesk_note", {"ticket_id": ticket_id, "note": f"Auto-categorized as general inquiry. {mold['policy_params'].get('reply_signature', '')}"})
    state["processed_events"].append(event_key)
    return {"status": "handled", "summary": f"General ticket {ticket_id} acknowledged (v1)"}


def handle_refund_request(ticket_id, payload, mold, state, virtual_now):
    amount = payload.get("amount")
    product_category = payload.get("product_category", "")
    purchase_date = payload.get("purchase_date")
    
    policy = mold["policy_params"]
    window_days = policy.get("window_days", 14)
    late_window_days = policy.get("late_window_days", 60)
    defect_window_days = policy.get("defect_window_days", 365)
    approval_limit = policy.get("approval_limit_usd", 300.0)
    excluded_categories = policy.get("refund_product_categories_excluded", [])
    
    # Check excluded category
    if product_category in excluded_categories:
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refunds not available for {product_category}. {policy.get('reply_signature', '')}"})
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "rejected"})
        state["processed_events"].append(f"ticket:{ticket_id}")
        return {"status": "handled", "summary": f"Refund rejected: excluded category {product_category} (R1, v1)"}
    
    # Check time window
    if purchase_date:
        days = days_between(purchase_date, virtual_now)
        if days > defect_window_days:
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Purchase too old ({days} days > {defect_window_days}). {policy.get('reply_signature', '')}"})
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "rejected"})
            state["processed_events"].append(f"ticket:{ticket_id}")
            return {"status": "handled", "summary": f"Refund rejected: outside defect window (R1, v1)"}
        elif days > late_window_days:
            # Late window - may need approval
            pass
        elif days > window_days:
            # Late window
            pass
    
    # Check amount limit
    if amount and amount > approval_limit:
        # Request approval
        approval_key = make_idempotency_key("refund_approval", ticket_id)
        result = call_world("teamchat_request_approval", {
            "channel": policy.get("approval_channel", "#it-ops"),
            "message": f"Refund request {ticket_id}: ${amount:.2f} for {product_category}. Approve?",
            "amount_usd": amount,
            "metadata": {"ticket_id": ticket_id, "type": "refund"}
        }, idempotency_key=approval_key)
        
        if "error" not in result:
            approval_id = result.get("approval_id")
            if approval_id:
                state["pending_approvals"][approval_id] = {
                    "type": "refund",
                    "ticket_id": ticket_id,
                    "amount": amount,
                    "payload": payload
                }
                call_world("helpdesk_note", {"ticket_id": ticket_id, "note": f"Approval requested for refund ${amount:.2f} (approval_id: {approval_id})"})
                call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "pending_approval"})
                state["processed_events"].append(f"ticket:{ticket_id}")
                return {"status": "deferred", "summary": f"Refund ${amount:.2f} pending approval {approval_id} (R1, v1)"}
    
    # Auto-approve small refunds within window
    call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refund approved for ${amount:.2f}. {policy.get('reply_signature', '')}"})
    call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "approved"})
    state["processed_events"].append(f"ticket:{ticket_id}")
    return {"status": "handled", "summary": f"Refund ${amount:.2f} auto-approved (R1, v1)"}


def handle_hardware_request(ticket_id, payload, mold, state, virtual_now):
    amount = payload.get("amount", 0)
    policy = mold["policy_params"]
    hardware_limit = policy.get("hardware_approval_amount_usd", 300)
    
    if amount > hardware_limit:
        approval_key = make_idempotency_key("hardware_approval", ticket_id)
        result = call_world("teamchat_request_approval", {
            "channel": policy.get("approval_channel", "#it-ops"),
            "message": f"Hardware request {ticket_id}: ${amount:.2f} exceeds ${hardware_limit}. Approve?",
            "amount_usd": amount,
            "metadata": {"ticket_id": ticket_id, "type": "hardware"}
        }, idempotency_key=approval_key)
        
        if "error" not in result:
            approval_id = result.get("approval_id")
            if approval_id:
                state["pending_approvals"][approval_id] = {
                    "type": "hardware",
                    "ticket_id": ticket_id,
                    "amount": amount,
                    "payload": payload
                }
                call_world("helpdesk_note", {"ticket_id": ticket_id, "note": f"Hardware approval requested (approval_id: {approval_id})"})
                call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "pending_approval"})
                state["processed_events"].append(f"ticket:{ticket_id}")
                return {"status": "deferred", "summary": f"Hardware ${amount:.2f} pending approval {approval_id} (R2, v1)"}
    
    call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Hardware request approved. {policy.get('reply_signature', '')}"})
    call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "approved"})
    state["processed_events"].append(f"ticket:{ticket_id}")
    return {"status": "handled", "summary": f"Hardware ${amount:.2f} auto-approved (R2, v1)"}


def handle_loan_request(ticket_id, payload, mold, state, virtual_now):
    asset_id = payload.get("asset_id")
    user_id = payload.get("user_id", payload.get("requester"))
    
    if not asset_id or not user_id:
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": "Missing asset_id or user_id for loan."})
        state["processed_events"].append(f"ticket:{ticket_id}")
        return {"status": "handled", "summary": f"Loan request missing fields (R3, v1)"}
    
    loan_key = make_idempotency_key("loan_assign", asset_id, user_id)
    result = call_world("assets_assign_loan", {"asset_id": asset_id, "user_id": user_id, "due_date": (parse_iso(virtual_now) + timedelta(days=mold["policy_params"].get("loan_max_duration_days", 14))).isoformat() + "Z"}, idempotency_key=loan_key)
    
    if "error" not in result:
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Loan assigned for asset {asset_id}. Due in {mold['policy_params'].get('loan_max_duration_days', 14)} days. {mold['policy_params'].get('reply_signature', '')}"})
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "completed"})
        state["processed_events"].append(f"ticket:{ticket_id}")
        return {"status": "handled", "summary": f"Loan assigned asset {asset_id} to {user_id} (R3, v1)"}
    
    call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Failed to assign loan: {result.get('error')}"})
    state["processed_events"].append(f"ticket:{ticket_id}")
    return {"status": "handled", "summary": f"Loan assignment failed (R3, v1)"}


def handle_approval_decided(payload, mold, state, virtual_now):
    approval_id = payload.get("approval_id")
    decision = payload.get("decision")  # "approved" or "denied"
    event_id = payload.get("event_id")
    
    if not approval_id or not decision:
        return {"status": "rejected", "summary": f"Missing approval_id or decision (v1)"}
    
    # Deduplicate
    dedup_key = f"approval:{approval_id}:{decision}"
    if dedup_key in state["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate approval decision ignored (R4, v1)"}
    
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"No pending action for approval {approval_id} (v1)"}
    
    ticket_id = pending.get("ticket_id")
    action_type = pending.get("type")
    
    if decision == "approved":
        if action_type == "refund":
            amount = pending.get("amount")
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Refund approved for ${amount:.2f}. {mold['policy_params'].get('reply_signature', '')}"})
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "approved"})
            state["processed_events"].append(dedup_key)
            return {"status": "handled", "summary": f"Refund ${amount:.2f} approved via approval {approval_id} (R1, v1)"}
        elif action_type == "hardware":
            amount = pending.get("amount")
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Hardware purchase approved for ${amount:.2f}. {mold['policy_params'].get('reply_signature', '')}"})
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "approved"})
            state["processed_events"].append(dedup_key)
            return {"status": "handled", "summary": f"Hardware ${amount:.2f} approved via approval {approval_id} (R2, v1)"}
    else:
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Request denied. {mold['policy_params'].get('reply_signature', '')}"})
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "rejected"})
        state["processed_events"].append(dedup_key)
        return {"status": "handled", "summary": f"Request denied via approval {approval_id} (v1)"}


def handle_schedule_overdue_check(payload, mold, state, virtual_now):
    policy = mold["policy_params"]
    max_days = policy.get("loan_max_duration_days", 14)
    
    result = call_world("loans_list_active", {})
    if "error" in result:
        return {"status": "handled", "summary": f"Overdue check failed: {result['error']} (R3, v1)"}
    
    loans = result.get("loans", [])
    overdue_count = 0
    
    for loan in loans:
        due_date = loan.get("due_date")
        if due_date:
            days_overdue = days_between(due_date, virtual_now)
            if days_overdue > 0:
                overdue_count += 1
                asset_id = loan.get("asset_id")
                user_id = loan.get("user_id")
                call_world("teamchat_post", {"channel": policy.get("approval_channel", "#it-ops"), "message": f"OVERDUE: Asset {asset_id} loaned to {user_id} is {days_overdue} days past due (due {due_date})."})
    
    return {"status": "handled", "summary": f"Overdue check found {overdue_count} overdue loans (R3, v1)"}


def handle_deliver(payload, mold, state, virtual_now):
    kind = payload.get("kind")
    
    if kind == "ticket.created":
        return handle_ticket_created(payload, mold, state, virtual_now)
    elif kind == "approval.decided":
        return handle_approval_decided(payload, mold, state, virtual_now)
    elif kind == "schedule.overdue_check":
        return handle_schedule_overdue_check(payload, mold, state, virtual_now)
    elif kind in ("refund_requested", "refund_approved", "refund_escalated", "refund_processed",
                  "loan_assigned", "loan_overdue", "loan_returned",
                  "approval_requested", "approval_granted", "approval_denied",
                  "helpdesk_reply_sent", "helpdesk_note_added",
                  "teamchat_message_posted", "teamchat_approval_requested"):
        # Acknowledge but no action needed
        state["processed_events"].append(f"{kind}:{payload.get('event_id', 'unknown')}")
        return {"status": "handled", "summary": f"Event {kind} acknowledged (v1)"}
    else:
        return {"status": "rejected", "summary": f"Unknown event kind: {kind} (v1)"}


def main():
    mold = load_mold()
    version = mold.get("version", "v1")
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {})
        
        if method == "health":
            resp = {"id": req_id, "result": {"ok": True, "version": version}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
        elif method == "deliver":
            with STATE_LOCK:
                state = load_state()
                virtual_now = params.get("virtual_now", mold["policy_params"].get("virtual_now", "2026-12-15T11:00:00Z"))
                payload = params.get("payload", {})
                
                try:
                    result = handle_deliver(payload, mold, state, virtual_now)
                except Exception as e:
                    result = {"status": "rejected", "summary": f"Internal error: {e} (v1)"}
                
                save_state(state)
                
                resp = {"id": req_id, "result": result}
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()
        else:
            resp = {"id": req_id, "error": f"Unknown method: {method}"}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()

if __name__ == "__main__":
    main()
