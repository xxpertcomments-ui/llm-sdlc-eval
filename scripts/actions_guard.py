"""Anti-blast preflight guard for GitHub Actions workflow dispatch.

Keeps workflow execution safe against account-level abuse/ban triggers:
1. Refuses if any active workflow YAML defines a ``schedule`` cron trigger or
   self-retriggering ``gh workflow run`` loop.
2. Refuses new runs if another run is already active, the cooldown window since
   the prior run has not elapsed, or the 24-hour run ceiling is reached.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]


def check_workflow_files(workflows_dir: Path) -> list[str]:
    """Return policy violations across active ``*.yml``/``*.yaml`` workflow files."""
    violations: list[str] = []
    if not workflows_dir.is_dir():
        return violations
    for path in sorted(list(workflows_dir.glob("*.yml")) + list(workflows_dir.glob("*.yaml"))):
        text = path.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^\s*schedule\s*:", text, re.M) or re.search(r"^\s*-\s*cron\s*:", text, re.M):
            violations.append(f"{path.name}: scheduled cron trigger is forbidden")
        if re.search(r"\bgh\s+workflow\s+run\b", text):
            violations.append(f"{path.name}: self-dispatching `gh workflow run` loop is forbidden")
    return violations


def _parse_iso(stamp: str) -> datetime | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def fetch_recent_runs(repo: str, limit: int = 40) -> list[dict]:
    """Query recent workflow runs via ``gh api``; fail closed on transport errors."""
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/actions/runs?per_page={int(limit)}", "--jq", ".workflow_runs"],
        capture_output=True, text=True, timeout=45, encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "gh api actions/runs failed").strip()[:400])
    data = json.loads(result.stdout or "[]")
    if not isinstance(data, list):
        raise RuntimeError("unexpected workflow_runs payload shape")
    return data


def evaluate_guard(
    runs: list[dict],
    workflows_dir: Path,
    current_run_id: str | int | None = None,
    cooldown_minutes: int = 120,
    max_runs_24h: int = 8,
    max_concurrent: int = 1,
    force: bool = False,
    now: datetime | None = None,
) -> dict:
    """Decide cleanly whether an Actions run is permitted right now."""
    now = now or datetime.now(timezone.utc)
    violations = check_workflow_files(workflows_dir)
    if violations:
        return {"allowed": False, "reason": "; ".join(violations), "violations": violations}

    current = str(current_run_id or "").strip()
    others = [r for r in runs if str(r.get("id") or "") != current]
    active = [r for r in others if r.get("status") in ("queued", "in_progress", "waiting", "pending")]
    if len(active) >= max(1, int(max_concurrent)):
        return {
            "allowed": False,
            "reason": f"{len(active)} other workflow run(s) already active; refusing concurrent blast",
            "active_run_ids": [r.get("id") for r in active],
        }

    cutoff_24h = now - timedelta(hours=24)
    recent_24h = []
    latest_dt = None
    for run in others:
        created = _parse_iso(str(run.get("created_at") or ""))
        if not created:
            continue
        if latest_dt is None or created > latest_dt:
            latest_dt = created
        if created >= cutoff_24h:
            recent_24h.append(run)

    if not force:
        if len(recent_24h) >= max(1, int(max_runs_24h)):
            return {
                "allowed": False,
                "reason": f"24h cap reached ({len(recent_24h)}/{max_runs_24h} runs in last 24h)",
                "runs_24h": len(recent_24h),
            }
        if latest_dt is not None and cooldown_minutes > 0:
            elapsed_minutes = (now - latest_dt).total_seconds() / 60.0
            if elapsed_minutes < cooldown_minutes:
                return {
                    "allowed": False,
                    "reason": (
                        f"cooldown active ({elapsed_minutes:.1f}m elapsed < {cooldown_minutes}m minimum)"
                    ),
                    "elapsed_minutes": round(elapsed_minutes, 1),
                    "runs_24h": len(recent_24h),
                }

    return {
        "allowed": True,
        "reason": "OK",
        "active_others": len(active),
        "runs_24h": len(recent_24h),
    }


def _write_github_output(verdict: dict) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as handle:
        handle.write(f"allowed={'true' if verdict.get('allowed') else 'false'}\n")
        reason = str(verdict.get("reason") or "").replace("\r", " ").replace("\n", " ")
        handle.write(f"reason={reason}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    parser.add_argument("--workflows-dir", type=Path, default=REPO_ROOT / ".github" / "workflows")
    parser.add_argument("--cooldown-minutes", type=int, default=120)
    parser.add_argument("--max-runs-24h", type=int, default=8)
    parser.add_argument("--max-concurrent", type=int, default=1)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 when blocked")
    args = parser.parse_args(argv)

    violations = check_workflow_files(args.workflows_dir)
    if violations:
        verdict = {"allowed": False, "reason": "; ".join(violations), "violations": violations}
        _write_github_output(verdict)
        print(json.dumps(verdict, ensure_ascii=False), flush=True)
        return 1

    if not args.repo:
        verdict = {"allowed": False, "reason": "GITHUB_REPOSITORY is not set"}
        _write_github_output(verdict)
        print(json.dumps(verdict, ensure_ascii=False), flush=True)
        return 1

    try:
        runs = fetch_recent_runs(args.repo)
    except Exception as exc:
        verdict = {"allowed": False, "reason": f"guard_api_error: {exc}"}
        _write_github_output(verdict)
        print(json.dumps(verdict, ensure_ascii=False), flush=True)
        return 1 if args.strict else 0

    verdict = evaluate_guard(
        runs,
        args.workflows_dir,
        current_run_id=args.run_id,
        cooldown_minutes=args.cooldown_minutes,
        max_runs_24h=args.max_runs_24h,
        max_concurrent=args.max_concurrent,
        force=args.force,
    )
    _write_github_output(verdict)
    print(json.dumps(verdict, ensure_ascii=False), flush=True)
    return 1 if (args.strict and not verdict.get("allowed")) else 0


if __name__ == "__main__":
    raise SystemExit(main())
