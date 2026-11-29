"""Read-only access to the production entry verifier for an agent's own rows."""
import argparse
import json
from pathlib import Path

from actions_github import GitHub, StateStore
from agent_door import task_history_snapshot
from cline_entry_door import verify_model_rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--path', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=0, help='Maximum rows to verify (0 for all)')
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.path.read_text(encoding='utf-8').splitlines() if line.strip()]
    rows.sort(key=lambda r: float(r.get('reward_usd', 0) or 0), reverse=True)
    if args.limit and args.limit > 0:
        rows = rows[:args.limit]
    api = GitHub()
    result = verify_model_rows(rows, admission_client=api)
    store = StateStore(api)
    history = []
    admitted = []
    refused = list(result.get('refused') or [])
    for row in result.get('admitted') or []:
        task_id = row.get('admission', {}).get('task_id')
        state, _ = store.read(task_id) if task_id else (None, None)
        if state:
            history.append(state)
            status = state.get('status', '')
            from actions_dispatch import retry_eligible
            source_rev = row.get('admission', {}).get('source_revision')
            prev_rev = (state.get('admission') or {}).get('source_revision')
            source_changed = bool(source_rev and prev_rev and source_rev != prev_rev)
            if not retry_eligible(state) and not source_changed:
                refused.append({
                    'repo': row.get('repo'),
                    'issue': row.get('issue'),
                    'reason': f"Existing durable task state: {status}",
                })
                continue
        admitted.append(row)
    result['admitted'] = admitted
    result['refused'] = refused
    result['task_history'] = task_history_snapshot(history)
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0 if result.get('admitted') and not result.get('refused') and not result.get('unpriced') else 1


if __name__ == '__main__':
    raise SystemExit(main())
