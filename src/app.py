import sys
import json
import os
import hashlib
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional


class StateStore:
    def __init__(self, path: Optional[str]):
        self.path = path
        self.lock = threading.Lock()
        self.data = {"processed_events": [], "pending_approvals": {}, "completed_actions": []}
        if path and os.path.exists(path):
            try:
                with open(path, 'r') as f:
                    self.data = json.load(f)
            except Exception:
                pass
    def load(self):
        if self.path and os.path.exists(self.path):
            with self.lock:
                with open(self.path, 'r') as f:
                    self.data = json.load(f)
    def save(self):
        if not self.path:
            return
        with self.lock:
            tmp = self.path + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(self.data, f)
            os.replace(tmp, self.path)
    def is_processed(self, event_id: str) -> bool:
        return event_id in self.data.get('processed_events', [])
    def mark_processed(self, event_id: str):
        self.data.setdefault('processed_events', []).append(event_id)
        self.save()
    def add_pending_approval(self, approval_id: str, action: Dict):
        self.data.setdefault('pending_approvals', {})[approval_id] = action
        self.save()
    def get_pending_approval(self, approval_id: str) -> Optional[Dict]:
        return self.data.get('pending_approvals', {}).get(approval_id)
    def remove_pending_approval(self, approval_id: str):
        if approval_id in self.data.get('pending_approvals', {}):
            del self.data['pending_approvals'][approval_id]
            self.save()
    def is_action_completed(self, action_key: str) -> bool:
        return action_key in self.data.get('completed_actions', [])
    def mark_action_completed(self, action_key: str):
        self.data.setdefault('completed_actions', []).append(action_key)
        self.save()


class MoldApp:
    def __init__(self):
        self.mold_path = Path(__file__).parent / 'mold.json'
        self.mold = self.load_mold()
        self.state = StateStore(os.environ.get('RUNTIME_STATE_PATH'))
        self.request_id = 0
        self.lock = threading.Lock()
    def load_mold(self) -> Dict:
        with open(self.mold_path, 'r') as f:
            return json.load(f)
    def next_cid(self) -> int:
        with self.lock:
            self.request_id += 1
            return self.request_id
    def world_call(self, tool_name: str, arguments: Dict, idempotency_key: Optional[str] = None) -> Dict:
        cid = self.next_cid()
        req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments}}
        if idempotency_key:
            req['params']['idempotency_key'] = idempotency_key
        sys.stdout.write(json.dumps(req) + '\n')
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            return {"error": "EOF"}
        resp = json.loads(line)
        if 'error' in resp:
            return {"error": resp['error']}
        return resp.get('result', {})
    def parse_virtual_now(self, virtual_now: str) -> datetime:
        return datetime.fromisoformat(virtual_now.replace('Z', '+00:00'))
    def days_between(self, start: datetime, end: datetime) -> int:
        return (end - start).days
    def make_idempotency_key(self, *parts: str) -> str:
        s = '|'.join(parts)
        return hashlib.sha256(s.encode()).hexdigest()[:32]
    def handle_health(self, req_id: Any) -> Dict:
        return {"id": req_id, "result": {"ok": True, "version": self.mold.get('version', 'v1')}}
    def handle_deliver(self, req_id: Any, params: Dict) -> Dict:
        kind = params.get('kind')
        virtual_now = params.get('virtual_now', self.mold.get('policy_params', {}).get('virtual_now', '2026-12-15T11:00:00Z'))
        payload = params.get('payload', {})
        event_id = payload.get('event_id') or payload.get('id') or f"{kind}-{virtual_now}"
        self.state.load()
        if self.state.is_processed(event_id):
            return {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored (v{self.mold.get('version')})"}}
        try:
            if kind == 'ticket.created':
                return self.handle_ticket_created(req_id, event_id, virtual_now, payload)
            elif kind == 'refund_requested':
                return self.handle_refund_requested(req_id, event_id, virtual_now, payload)
            elif kind == 'approval.decided':
                return self.handle_approval_decided(req_id, event_id, virtual_now, payload)
            elif kind == 'schedule.overdue_check':
                return self.handle_overdue_check(req_id, event_id, virtual_now, payload)
            elif kind == 'loan_assigned':
                return self.handle_loan_assigned(req_id, event_id, virtual_now, payload)
            elif kind == 'loan_returned':
                return self.handle_loan_returned(req_id, event_id, virtual_now, payload)
            else:
                return {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown event kind {kind} (v{self.mold.get('version')})"}}
        except Exception as e:
            return {"id": req_id, "result": {"status": "rejected", "summary": f"Error handling {kind}: {e} (v{self.mold.get('version')})"}}
        finally:
            self.state.mark_processed(event_id)
    def handle_ticket_created(self, req_id: Any, event_id: str, virtual_now: str, payload: Dict) -> Dict:
        subject = payload.get('subject', '').lower()
        description = payload.get('description', '').lower()
        ticket_id = payload.get('ticket_id')
        if 'refund' in subject or 'refund' in description:
            return self.handle_refund_requested(req_id, event_id, virtual_now, payload)
        elif 'hardware' in subject or 'hardware' in description or 'purchase' in subject:
            return self.handle_hardware_request(req_id, event_id, virtual_now, payload)
        elif 'loan' in subject or 'equipment' in subject:
            return self.handle_loan_request(req_id, event_id, virtual_now, payload)
        else:
            self.world_call('helpdesk_note', {'ticket_id': ticket_id, 'body': f'Auto-triaged: no matching policy for ticket {ticket_id}'}, self.make_idempotency_key('note', ticket_id, 'triaged'))
            return {"id": req_id, "result": {"status": "handled", "summary": f"Ticket {ticket_id} triaged, no action (v{self.mold.get('version')})"}}
    def handle_refund_requested(self, req_id: Any, event_id: str, virtual_now: str, payload: Dict) -> Dict:
        ticket_id = payload.get('ticket_id')
        amount = float(payload.get('amount', 0))
        category = payload.get('category', '')
        purchase_date_str = payload.get('purchase_date')
        policy = self.mold.get('policy_params', {})
        window_days = policy.get('window_days', 14)
        late_window_days = policy.get('late_window_days', 60)
        defect_window_days = policy.get('defect_window_days', 365)
        approval_limit = policy.get('approval_limit_usd', 300.0)
        excluded_categories = policy.get('refund_product_categories_excluded', [])
        now = self.parse_virtual_now(virtual_now)
        if category in excluded_categories:
            self.world_call('helpdesk_reply', {'ticket_id': ticket_id, 'body': f'Refund denied: category {category} is excluded from refunds. {policy.get("reply_signature", "")}'}, self.make_idempotency_key('reply', ticket_id, 'denied_excluded'))
            self.world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'closed'}, self.make_idempotency_key('status', ticket_id, 'closed_excluded'))
            return {"id": req_id, "result": {"status": "handled", "summary": f"Refund denied for ticket {ticket_id}: excluded category {category} (R1, v{self.mold.get('version')})"}}
        if not purchase_date_str:
            self.world_call('helpdesk_reply', {'ticket_id': ticket_id, 'body': f'Refund request requires purchase date. {policy.get("reply_signature", "")}'}, self.make_idempotency_key('reply', ticket_id, 'need_date'))
            return {"id": req_id, "result": {"status": "deferred", "summary": f"Refund ticket {ticket_id} needs purchase date (R1, v{self.mold.get('version')})"}}
        purchase_date = datetime.fromisoformat(purchase_date_str.replace('Z', '+00:00'))
        days_elapsed = self.days_between(purchase_date, now)
        if days_elapsed <= window_days:
            eligible = True
            refund_amount = round(amount, 2)
            reason = 'within standard window'
        elif days_elapsed <= late_window_days:
            eligible = True
            refund_amount = round(amount, 2)
            reason = 'within late window (store credit)'
        elif days_elapsed <= defect_window_days:
            eligible = True
            refund_amount = round(amount, 2)
            reason = 'within defect window'
        else:
            eligible = False
            refund_amount = 0.0
            reason = 'outside all policy windows'
        if not eligible:
            self.world_call('helpdesk_reply', {'ticket_id': ticket_id, 'body': f'Refund denied: purchase was {days_elapsed} days ago ({reason}). {policy.get("reply_signature", "")}'}, self.make_idempotency_key('reply', ticket_id, 'denied_window'))
            self.world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'closed'}, self.make_idempotency_key('status', ticket_id, 'closed_window'))
            return {"id": req_id, "result": {"status": "handled", "summary": f"Refund denied for ticket {ticket_id}: {reason} (R1, v{self.mold.get('version')})"}}
        if refund_amount > approval_limit:
            approval_resp = self.world_call('teamchat_request_approval', {'channel': policy.get('approval_channel', '#it-ops'), 'message': f'Refund approval needed: ticket {ticket_id}, amount ${refund_amount:.2f}, category {category}, {reason}'}, self.make_idempotency_key('approval', ticket_id, str(refund_amount)))
            approval_id = approval_resp.get('approval_id')
            if approval_id:
                self.state.add_pending_approval(approval_id, {'type': 'refund', 'ticket_id': ticket_id, 'amount': refund_amount, 'category': category, 'reason': reason, 'virtual_now': virtual_now})
                self.world_call('helpdesk_note', {'ticket_id': ticket_id, 'body': f'Refund ${refund_amount:.2f} pending approval (ID: {approval_id}). {policy.get("reply_signature", "")}'}, self.make_idempotency_key('note', ticket_id, 'pending_approval'))
                return {"id": req_id, "result": {"status": "deferred", "summary": f"Refund ${refund_amount:.2f} for ticket {ticket_id} pending approval {approval_id} (R1, v{self.mold.get('version')})"}}
        self.world_call('helpdesk_reply', {'ticket_id': ticket_id, 'body': f'Refund approved: ${refund_amount:.2f} ({reason}). {policy.get("reply_signature", "")}'}, self.make_idempotency_key('reply', ticket_id, 'approved_auto'))
        self.world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'resolved'}, self.make_idempotency_key('status', ticket_id, 'resolved_auto'))
        return {"id": req_id, "result": {"status": "handled", "summary": f"Refund ${refund_amount:.2f} auto-approved for ticket {ticket_id} ({reason}) (R1, v{self.mold.get('version')})"}}
    def handle_hardware_request(self, req_id: Any, event_id: str, virtual_now: str, payload: Dict) -> Dict:
        ticket_id = payload.get('ticket_id')
        amount = float(payload.get('amount', 0))
        policy = self.mold.get('policy_params', {})
        hardware_limit = policy.get('hardware_approval_amount_usd', 300)
        if amount > hardware_limit:
            approval_resp = self.world_call('teamchat_request_approval', {'channel': policy.get('approval_channel', '#it-ops'), 'message': f'Hardware purchase approval needed: ticket {ticket_id}, amount ${amount:.2f}'}, self.make_idempotency_key('approval', ticket_id, f'hw_{amount}'))
            approval_id = approval_resp.get('approval_id')
            if approval_id:
                self.state.add_pending_approval(approval_id, {'type': 'hardware', 'ticket_id': ticket_id, 'amount': amount, 'virtual_now': virtual_now})
                self.world_call('helpdesk_note', {'ticket_id': ticket_id, 'body': f'Hardware purchase ${amount:.2f} pending approval (ID: {approval_id}).'}, self.make_idempotency_key('note', ticket_id, 'hw_pending'))
                return {"id": req_id, "result": {"status": "deferred", "summary": f"Hardware ${amount:.2f} for ticket {ticket_id} pending approval {approval_id} (R2, v{self.mold.get('version')})"}}
        self.world_call('helpdesk_reply', {'ticket_id': ticket_id, 'body': f'Hardware purchase ${amount:.2f} approved (under ${hardware_limit} limit).'}, self.make_idempotency_key('reply', ticket_id, 'hw_approved'))
        return {"id": req_id, "result": {"status": "handled", "summary": f"Hardware ${amount:.2f} auto-approved for ticket {ticket_id} (R2, v{self.mold.get('version')})"}}
    def handle_loan_request(self, req_id: Any, event_id: str, virtual_now: str, payload: Dict) -> Dict:
        ticket_id = payload.get('ticket_id')
        asset_id = payload.get('asset_id')
        user_id = payload.get('user_id')
        policy = self.mold.get('policy_params', {})
        max_days = policy.get('loan_max_duration_days', 14)
        if not asset_id or not user_id:
            self.world_call('helpdesk_reply', {'ticket_id': ticket_id, 'body': 'Loan request requires asset_id and user_id.'}, self.make_idempotency_key('reply', ticket_id, 'loan_missing'))
            return {"id": req_id, "result": {"status": "deferred", "summary": f"Loan ticket {ticket_id} missing asset/user (R3, v{self.mold.get('version')})"}}
        self.world_call('assets_assign_loan', {'asset_id': asset_id, 'user_id': user_id, 'due_days': max_days}, self.make_idempotency_key('loan', asset_id, user_id, virtual_now))
        self.world_call('helpdesk_reply', {'ticket_id': ticket_id, 'body': f'Loan assigned: asset {asset_id} to user {user_id} for {max_days} days.'}, self.make_idempotency_key('reply', ticket_id, 'loan_assigned'))
        return {"id": req_id, "result": {"status": "handled", "summary": f"Loan asset {asset_id} to user {user_id} for {max_days} days (R3, v{self.mold.get('version')})"}}
    def handle_approval_decided(self, req_id: Any, event_id: str, virtual_now: str, payload: Dict) -> Dict:
        approval_id = payload.get('approval_id')
        decision = payload.get('decision')
        if not approval_id or not decision:
            return {"id": req_id, "result": {"status": "rejected", "summary": f"approval.decided missing approval_id or decision (v{self.mold.get('version')})"}}
        pending = self.state.get_pending_approval(approval_id)
        if not pending:
            return {"id": req_id, "result": {"status": "handled", "summary": f"Approval {approval_id} not found or already processed (v{self.mold.get('version')})"}}
        self.state.remove_pending_approval(approval_id)
        action_key = f"{pending['type']}_{pending['ticket_id']}_{approval_id}"
        if self.state.is_action_completed(action_key):
            return {"id": req_id, "result": {"status": "handled", "summary": f"Action {action_key} already completed (v{self.mold.get('version')})"}}
        policy = self.mold.get('policy_params', {})
        if decision == 'approved':
            if pending['type'] == 'refund':
                self.world_call('helpdesk_reply', {'ticket_id': pending['ticket_id'], 'body': f'Refund approved: ${pending["amount"]:.2f} ({pending["reason"]}). {policy.get("reply_signature", "")}'}, self.make_idempotency_key('reply', pending['ticket_id'], 'approved_manual'))
                self.world_call('helpdesk_set_status', {'ticket_id': pending['ticket_id'], 'status': 'resolved'}, self.make_idempotency_key('status', pending['ticket_id'], 'resolved_manual'))
                self.state.mark_action_completed(action_key)
                return {"id": req_id, "result": {"status": "handled", "summary": f"Refund ${pending['amount']:.2f} approved via approval {approval_id} (R1, v{self.mold.get('version')})"}}
            elif pending['type'] == 'hardware':
                self.world_call('helpdesk_reply', {'ticket_id': pending['ticket_id'], 'body': f'Hardware purchase ${pending["amount"]:.2f} approved.'}, self.make_idempotency_key('reply', pending['ticket_id'], 'hw_approved_manual'))
                self.state.mark_action_completed(action_key)
                return {"id": req_id, "result": {"status": "handled", "summary": f"Hardware ${pending['amount']:.2f} approved via approval {approval_id} (R2, v{self.mold.get('version')})"}}
        else:
            if pending['type'] == 'refund':
                self.world_call('helpdesk_reply', {'ticket_id': pending['ticket_id'], 'body': f'Refund request denied by approver. {policy.get("reply_signature", "")}'}, self.make_idempotency_key('reply', pending['ticket_id'], 'denied_manual'))
                self.world_call('helpdesk_set_status', {'ticket_id': pending['ticket_id'], 'status': 'closed'}, self.make_idempotency_key('status', pending['ticket_id'], 'closed_manual'))
            elif pending['type'] == 'hardware':
                self.world_call('helpdesk_reply', {'ticket_id': pending['ticket_id'], 'body': 'Hardware purchase request denied by approver.'}, self.make_idempotency_key('reply', pending['ticket_id'], 'hw_denied_manual'))
            self.state.mark_action_completed(action_key)
            return {"id": req_id, "result": {"status": "handled", "summary": f"Approval {approval_id} denied for {pending['type']} (v{self.mold.get('version')})"}}
    def handle_overdue_check(self, req_id: Any, event_id: str, virtual_now: str, payload: Dict) -> Dict:
        policy = self.mold.get('policy_params', {})
        max_days = policy.get('loan_max_duration_days', 14)
        now = self.parse_virtual_now(virtual_now)
        loans_resp = self.world_call('loans_list_active', {})
        loans = loans_resp.get('loans', [])
        overdue_count = 0
        for loan in loans:
            assigned_str = loan.get('assigned_at')
            if not assigned_str:
                continue
            assigned = datetime.fromisoformat(assigned_str.replace('Z', '+00:00'))
            days = self.days_between(assigned, now)
            if days > max_days:
                overdue_count += 1
                asset_id = loan.get('asset_id')
                user_id = loan.get('user_id')
                self.world_call('teamchat_post', {'channel': policy.get('approval_channel', '#it-ops'), 'message': f'LOAN OVERDUE: asset {asset_id} assigned to user {user_id} for {days} days (limit {max_days})'}, self.make_idempotency_key('overdue', asset_id, user_id, str(days)))
        return {"id": req_id, "result": {"status": "handled", "summary": f"Overdue check found {overdue_count} overdue loans (R3, v{self.mold.get('version')})"}}
    def handle_loan_assigned(self, req_id: Any, event_id: str, virtual_now: str, payload: Dict) -> Dict:
        return {"id": req_id, "result": {"status": "handled", "summary": f"Loan assigned event recorded (v{self.mold.get('version')})"}}
    def handle_loan_returned(self, req_id: Any, event_id: str, virtual_now: str, payload: Dict) -> Dict:
        return {"id": req_id, "result": {"status": "handled", "summary": f"Loan returned event recorded (v{self.mold.get('version')})"}}
    def run(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                continue
            req_id = req.get('id')
            method = req.get('method')
            params = req.get('params', {})
            if method == 'health':
                resp = self.handle_health(req_id)
            elif method == 'deliver':
                resp = self.handle_deliver(req_id, params)
            else:
                resp = {"id": req_id, "error": f"Unknown method {method}"}
            sys.stdout.write(json.dumps(resp) + '\n')
            sys.stdout.flush()

if __name__ == '__main__':
    MoldApp().run()
