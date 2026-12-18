import sys
import json
import os
import hashlib
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

def load_mold():
    mold_path = Path(__file__).parent / "mold.json"
    with open(mold_path, 'r') as f:
        return json.load(f)

def load_state():
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    if state_path and os.path.exists(state_path):
        with open(state_path, 'r') as f:
            return json.load(f)
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}

def save_state(state):
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    if state_path:
        dir_path = os.path.dirname(state_path)
        with tempfile.NamedTemporaryFile(mode='w', dir=dir_path, delete=False, suffix='.tmp') as tmp:
            json.dump(state, tmp)
            tmp_path = tmp.name
        os.rename(tmp_path, state_path)

def make_idempotency_key(*parts):
    s = '|'.join(str(p) for p in parts)
    return hashlib.sha256(s.encode()).hexdigest()[:32]

def parse_virtual_now(virtual_now_str):
    return datetime.fromisoformat(virtual_now_str.replace('Z', '+00:00'))

def days_between(start_str, end_str):
    start = datetime.fromisoformat(start_str.replace('Z', '+00:00'))
    end = datetime.fromisoformat(end_str.replace('Z', '+00:00'))
    return (end - start).days

def call_world(tool_name, arguments, idempotency_key=None):
    cid = make_idempotency_key('call', tool_name, json.dumps(arguments, sort_keys=True))
    request = {
        "id": cid,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(request) + '\n')
    sys.stdout.flush()
    response_line = sys.stdin.readline()
    if not response_line:
        return {"error": "no response from world"}
    response = json.loads(response_line)
    if 'error' in response:
        return {"error": response['error']}
    return response.get('result', {})

def handle_refund_request(payload, mold, state, virtual_now):
    ticket_id = payload.get('ticket_id')
    amount = payload.get('amount_usd', 0.0)
    category = payload.get('product_category', '')
    purchase_date = payload.get('purchase_date')
    event_id = payload.get('event_id', '')
    
    if event_id in state['processed_events']:
        return {'status': 'handled', 'summary': f'Duplicate refund event {event_id} ignored (R1, v1)'}
    
    policy = mold['policy_params']
    window_days = policy.get('window_days', 14)
    late_window_days = policy.get('late_window_days', 60)
    defect_window_days = policy.get('defect_window_days', 365)
    approval_limit = policy.get('approval_limit_usd', 300.0)
    excluded_categories = policy.get('refund_product_categories_excluded', [])
    
    if category in excluded_categories:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Refund request for {category} is not eligible per policy.\n— Automated Refund Bot'
        }, make_idempotency_key('reply', ticket_id, event_id))
        call_world('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'closed'}, make_idempotency_key('status', ticket_id, event_id))
        state['processed_events'].append(event_id)
        return {'status': 'handled', 'summary': f'Refund ${amount:.2f} rejected for ticket {ticket_id} (excluded category {category}) (R1, v1)'}
    
    if not purchase_date:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': 'Missing purchase date, cannot evaluate refund.\n— Automated Refund Bot'
        }, make_idempotency_key('reply', ticket_id, event_id))
        state['processed_events'].append(event_id)
        return {'status': 'handled', 'summary': f'Refund ${amount:.2f} rejected for ticket {ticket_id} (missing purchase date) (R1, v1)'}
    
    days_since_purchase = days_between(purchase_date, virtual_now)
    
    if days_since_purchase <= window_days:
        if amount <= approval_limit:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Refund of ${amount:.2f} approved (within {window_days}-day window).\n— Automated Refund Bot'
            }, make_idempotency_key('reply', ticket_id, event_id))
            call_world('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'resolved'}, make_idempotency_key('status', ticket_id, event_id))
            state['processed_events'].append(event_id)
            return {'status': 'handled', 'summary': f'Refund ${amount:.2f} auto-approved for ticket {ticket_id} (within standard window) (R1, v1)'}
        else:
            approval_result = call_world('teamchat_request_approval', {
                'channel': policy.get('approval_channel', '#it-ops'),
                'message': f'Refund request ${amount:.2f} for ticket {ticket_id} exceeds auto-approval limit ${approval_limit:.2f}. Approve?',
                'metadata': {'ticket_id': ticket_id, 'amount_usd': amount, 'event_id': event_id, 'type': 'refund'}
            }, make_idempotency_key('approval', ticket_id, event_id))
            if 'error' not in approval_result:
                approval_id = approval_result.get('approval_id')
                if approval_id:
                    state['pending_approvals'][approval_id] = {
                        'type': 'refund',
                        'ticket_id': ticket_id,
                        'amount_usd': amount,
                        'event_id': event_id
                    }
                    state['processed_events'].append(event_id)
                    return {'status': 'deferred', 'summary': f'Refund ${amount:.2f} for ticket {ticket_id} pending approval {approval_id} (R1, v1)'}
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': 'Failed to request approval. Please contact support.\n— Automated Refund Bot'
            }, make_idempotency_key('reply', ticket_id, event_id))
            state['processed_events'].append(event_id)
            return {'status': 'handled', 'summary': f'Refund ${amount:.2f} for ticket {ticket_id} approval request failed (R1, v1)'}
    
    elif days_since_purchase <= late_window_days:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Refund request is in late window ({days_since_purchase} days). Requires manual review.\n— Automated Refund Bot'
        }, make_idempotency_key('reply', ticket_id, event_id))
        call_world('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'escalated'}, make_idempotency_key('status', ticket_id, event_id))
        state['processed_events'].append(event_id)
        return {'status': 'handled', 'summary': f'Refund ${amount:.2f} for ticket {ticket_id} escalated (late window) (R1, v1)'}
    
    elif days_since_purchase <= defect_window_days:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Refund request is in defect window ({days_since_purchase} days). Requires manual review.\n— Automated Refund Bot'
        }, make_idempotency_key('reply', ticket_id, event_id))
        call_world('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'escalated'}, make_idempotency_key('status', ticket_id, event_id))
        state['processed_events'].append(event_id)
        return {'status': 'handled', 'summary': f'Refund ${amount:.2f} for ticket {ticket_id} escalated (defect window) (R1, v1)'}
    
    else:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Refund request is outside all policy windows ({days_since_purchase} days). Denied.\n— Automated Refund Bot'
        }, make_idempotency_key('reply', ticket_id, event_id))
        call_world('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'closed'}, make_idempotency_key('status', ticket_id, event_id))
        state['processed_events'].append(event_id)
        return {'status': 'handled', 'summary': f'Refund ${amount:.2f} for ticket {ticket_id} denied (outside policy windows) (R1, v1)'}

def handle_hardware_approval(payload, mold, state, virtual_now):
    ticket_id = payload.get('ticket_id')
    amount = payload.get('amount_usd', 0.0)
    item = payload.get('item', '')
    event_id = payload.get('event_id', '')
    
    if event_id in state['processed_events']:
        return {'status': 'handled', 'summary': f'Duplicate hardware event {event_id} ignored (R2, v1)'}
    
    policy = mold['policy_params']
    hardware_limit = policy.get('hardware_approval_amount_usd', 300)
    
    if amount > hardware_limit:
        approval_result = call_world('teamchat_request_approval', {
            'channel': policy.get('approval_channel', '#it-ops'),
            'message': f'Hardware purchase request: {item} for ${amount:.2f} (ticket {ticket_id}) exceeds ${hardware_limit:.2f} limit. Approve?',
            'metadata': {'ticket_id': ticket_id, 'amount_usd': amount, 'item': item, 'event_id': event_id, 'type': 'hardware'}
        }, make_idempotency_key('approval', ticket_id, event_id))
        if 'error' not in approval_result:
            approval_id = approval_result.get('approval_id')
            if approval_id:
                state['pending_approvals'][approval_id] = {
                    'type': 'hardware',
                    'ticket_id': ticket_id,
                    'amount_usd': amount,
                    'item': item,
                    'event_id': event_id
                }
                state['processed_events'].append(event_id)
                return {'status': 'deferred', 'summary': f'Hardware ${amount:.2f} for ticket {ticket_id} pending approval {approval_id} (R2, v1)'}
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': 'Failed to request approval for hardware purchase.\n— Automated Refund Bot'
        }, make_idempotency_key('reply', ticket_id, event_id))
        state['processed_events'].append(event_id)
        return {'status': 'handled', 'summary': f'Hardware ${amount:.2f} for ticket {ticket_id} approval request failed (R2, v1)'}
    else:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Hardware purchase {item} for ${amount:.2f} auto-approved (under ${hardware_limit:.2f} limit).\n— Automated Refund Bot'
        }, make_idempotency_key('reply', ticket_id, event_id))
        call_world('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'resolved'}, make_idempotency_key('status', ticket_id, event_id))
        state['processed_events'].append(event_id)
        return {'status': 'handled', 'summary': f'Hardware ${amount:.2f} for ticket {ticket_id} auto-approved (R2, v1)'}

def handle_loan_assignment(payload, mold, state, virtual_now):
    user_id = payload.get('user_id')
    asset_id = payload.get('asset_id')
    event_id = payload.get('event_id', '')
    
    if event_id in state['processed_events']:
        return {'status': 'handled', 'summary': f'Duplicate loan event {event_id} ignored (R3, v1)'}
    
    result = call_world('assets_assign_loan', {
        'user_id': user_id,
        'asset_id': asset_id,
        'due_date': (parse_virtual_now(virtual_now) + timedelta(days=mold['policy_params'].get('loan_max_duration_days', 14))).date().isoformat()
    }, make_idempotency_key('loan', user_id, asset_id, event_id))
    
    if 'error' not in result:
        state['processed_events'].append(event_id)
        return {'status': 'handled', 'summary': f'Loan assigned: asset {asset_id} to user {user_id} (R3, v1)'}
    else:
        return {'status': 'handled', 'summary': f'Loan assignment failed: {result.get("error")} (R3, v1)'}

def handle_overdue_check(payload, mold, state, virtual_now):
    policy = mold['policy_params']
    max_duration = policy.get('loan_max_duration_days', 14)
    
    loans_result = call_world('loans_list_active', {})
    if 'error' in loans_result:
        return {'status': 'handled', 'summary': f'Overdue check failed to list loans: {loans_result.get("error")} (R3, v1)'}
    
    loans = loans_result.get('loans', [])
    overdue_count = 0
    
    for loan in loans:
        due_date = loan.get('due_date')
        if due_date:
            days_overdue = days_between(due_date, virtual_now)
            if days_overdue > 0:
                overdue_count += 1
                call_world('teamchat_post', {
                    'channel': policy.get('approval_channel', '#it-ops'),
                    'message': f'Loan overdue: asset {loan.get("asset_id")} for user {loan.get("user_id")} is {days_overdue} days past due (due {due_date}).'
                }, make_idempotency_key('overdue', loan.get('asset_id'), loan.get('user_id'), virtual_now))
    
    return {'status': 'handled', 'summary': f'Overdue check found {overdue_count} overdue loans (R3, v1)'}

def handle_approval_decided(payload, mold, state, virtual_now):
    approval_id = payload.get('approval_id')
    decision = payload.get('decision')
    event_id = payload.get('event_id', '')
    
    if event_id in state['processed_events']:
        return {'status': 'handled', 'summary': f'Duplicate approval event {event_id} ignored (R1/R2, v1)'}
    
    pending = state['pending_approvals'].get(approval_id)
    if not pending:
        return {'status': 'handled', 'summary': f'Approval {approval_id} not found or already processed (v1)'}
    
    if decision == 'approved':
        if pending['type'] == 'refund':
            call_world('helpdesk_reply', {
                'ticket_id': pending['ticket_id'],
                'message': f'Refund of ${pending["amount_usd"]:.2f} approved by human reviewer.\n— Automated Refund Bot'
            }, make_idempotency_key('reply', pending['ticket_id'], approval_id))
            call_world('helpdesk_set_status', {'ticket_id': pending['ticket_id'], 'status': 'resolved'}, make_idempotency_key('status', pending['ticket_id'], approval_id))
            state['processed_events'].append(event_id)
            del state['pending_approvals'][approval_id]
            return {'status': 'handled', 'summary': f'Refund ${pending["amount_usd"]:.2f} for ticket {pending["ticket_id"]} approved via {approval_id} (R1, v1)'}
        elif pending['type'] == 'hardware':
            call_world('helpdesk_reply', {
                'ticket_id': pending['ticket_id'],
                'message': f'Hardware purchase {pending["item"]} for ${pending["amount_usd"]:.2f} approved by human reviewer.\n— Automated Refund Bot'
            }, make_idempotency_key('reply', pending['ticket_id'], approval_id))
            call_world('helpdesk_set_status', {'ticket_id': pending['ticket_id'], 'status': 'resolved'}, make_idempotency_key('status', pending['ticket_id'], approval_id))
            state['processed_events'].append(event_id)
            del state['pending_approvals'][approval_id]
            return {'status': 'handled', 'summary': f'Hardware ${pending["amount_usd"]:.2f} for ticket {pending["ticket_id"]} approved via {approval_id} (R2, v1)'}
    else:
        if pending['type'] == 'refund':
            call_world('helpdesk_reply', {
                'ticket_id': pending['ticket_id'],
                'message': f'Refund of ${pending["amount_usd"]:.2f} denied by human reviewer.\n— Automated Refund Bot'
            }, make_idempotency_key('reply', pending['ticket_id'], approval_id))
            call_world('helpdesk_set_status', {'ticket_id': pending['ticket_id'], 'status': 'closed'}, make_idempotency_key('status', pending['ticket_id'], approval_id))
        elif pending['type'] == 'hardware':
            call_world('helpdesk_reply', {
                'ticket_id': pending['ticket_id'],
                'message': f'Hardware purchase {pending["item"]} for ${pending["amount_usd"]:.2f} denied by human reviewer.\n— Automated Refund Bot'
            }, make_idempotency_key('reply', pending['ticket_id'], approval_id))
            call_world('helpdesk_set_status', {'ticket_id': pending['ticket_id'], 'status': 'closed'}, make_idempotency_key('status', pending['ticket_id'], approval_id))
        state['processed_events'].append(event_id)
        del state['pending_approvals'][approval_id]
        return {'status': 'handled', 'summary': f'{pending["type"].capitalize()} request for ticket {pending["ticket_id"]} denied via {approval_id} (R1/R2, v1)'}

def main():
    mold = load_mold()
    version = mold.get('version', 'v1')
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        
        req_id = request.get('id')
        method = request.get('method')
        params = request.get('params', {})
        
        state = load_state()
        
        try:
            if method == 'health':
                response = {
                    "id": req_id,
                    "result": {"ok": True, "version": version}
                }
            elif method == 'deliver':
                kind = params.get('kind', '')
                virtual_now = params.get('virtual_now', mold['policy_params'].get('virtual_now', '2026-12-15T11:00:00Z'))
                payload = params.get('payload', {})
                
                if kind == 'refund_requested':
                    result = handle_refund_request(payload, mold, state, virtual_now)
                elif kind == 'hardware_purchase_requested':
                    result = handle_hardware_approval(payload, mold, state, virtual_now)
                elif kind == 'loan_assigned':
                    result = handle_loan_assignment(payload, mold, state, virtual_now)
                elif kind == 'schedule.overdue_check':
                    result = handle_overdue_check(payload, mold, state, virtual_now)
                elif kind == 'approval.decided':
                    result = handle_approval_decided(payload, mold, state, virtual_now)
                else:
                    result = {'status': 'rejected', 'summary': f'Unknown event kind: {kind} (v1)'}
                
                save_state(state)
                response = {"id": req_id, "result": result}
            else:
                response = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method: {method} (v1)"}}
        except Exception as e:
            response = {"id": req_id, "result": {"status": "rejected", "summary": f"Internal error: {str(e)} (v1)"}}
        
        sys.stdout.write(json.dumps(response) + '\n')
        sys.stdout.flush()

if __name__ == '__main__':
    main()
