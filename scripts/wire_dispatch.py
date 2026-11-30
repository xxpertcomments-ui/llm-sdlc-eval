"""Transmit scouted work items from the laptop over the wire to GitHub Actions."""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import List, Optional

import actions_guard

DEFAULT_REPO = os.environ.get("BOUNTY_ACTIONS_REPO", "xxpertcomments-ui/llm-sdlc-eval")
DEFAULT_WORKFLOW = os.environ.get("BOUNTY_ACTIONS_WORKFLOW", "llm-eval-runner.yml")
MAX_INLINE_B64_CHARS = 60000
DEFAULT_RUNNER_TOKEN_FILE = Path(os.environ.get(
    "GH_RUNNER_TOKEN_FILE", r"D:\anonym\vault\gh_runner_token_xxpert.txt"
))
_GH_ISSUE_RE = re.compile(
    r"^(?:https?://github\.com/)?(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/issues/|#)(?P<number>\d+)/?$"
)


def _workflow_for_repo(repo: str, workflow: Optional[str]) -> str:
    if workflow:
        return workflow
    if str(repo or "").startswith("xxpertcomments-ui/"):
        return "llm-eval-runner.yml"
    if "bounty-control" in str(repo or ""):
        return "open-world-engine.yml"
    return DEFAULT_WORKFLOW


def _gh_env_for_repo(repo: str) -> Optional[dict]:
    if not str(repo or "").startswith("xxpertcomments-ui/"):
        return None
    tok = os.environ.get("GH_RUNNER_TOKEN", "").strip()
    if not tok and DEFAULT_RUNNER_TOKEN_FILE.is_file():
        tok = DEFAULT_RUNNER_TOKEN_FILE.read_text(encoding="utf-8", errors="replace").strip()
    if not tok:
        return None
    env = dict(os.environ)
    env["GH_TOKEN"] = tok
    return env


def build_github_issue_item(
    ref: str,
    *,
    amount_usd: float = 0.0,
    payer: str = "",
    quote: str = "",
    rail: str = "crypto",
) -> dict:
    """Build a minimal Element 2 work item from a GitHub issue reference (`owner/repo#N` or URL)."""
    match = _GH_ISSUE_RE.match(str(ref or "").strip())
    if not match:
        raise ValueError(f"Unsupported GitHub issue reference: {ref!r}")
    repo = match.group("repo")
    number = int(match.group("number"))
    url = f"https://github.com/{repo}/issues/{number}"
    return {
        "source": {"platform": "github", "url": url, "kind": "issue", "codebase": repo},
        "task": {"title": f"{repo}#{number}", "deliverable": f"Resolve GitHub issue {repo}#{number}"},
        "money": {
            "amount_usd": float(amount_usd or 0.0),
            "currency": "USD",
            "quote": quote or f"GitHub issue {url}",
            "payer": payer or repo.split("/")[0],
            "rail": rail or "crypto",
        },
        "route": {"kind": "pull_request", "where": url},
    }


def encode_work_items(items: List[dict]) -> str:
    """Serialize work items into a compact gzip+base64 wire string."""
    lines = "\n".join(json.dumps(item, ensure_ascii=False) for item in items)
    if lines:
        lines += "\n"
    compressed = gzip.compress(lines.encode("utf-8"), compresslevel=9)
    return base64.b64encode(compressed).decode("ascii")


def decode_work_items(payload_b64: str) -> List[dict]:
    """Decode wire string back into parsed work-item dicts."""
    raw = gzip.decompress(base64.b64decode(str(payload_b64 or "").strip())).decode("utf-8")
    return [json.loads(line) for line in raw.splitlines() if line.strip().startswith("{")]


def load_work_items(path: Path) -> List[dict]:
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    if str(path).lower().endswith(".jsonl"):
        return [json.loads(line) for line in text.splitlines() if line.strip().startswith("{")]
    data = json.loads(text)
    return data if isinstance(data, list) else [data]


def transmit(
    items: List[dict],
    repo: str = DEFAULT_REPO,
    workflow: Optional[str] = None,
    ref: str = "main",
    engines: int = 4,
    delivery_seconds: int = 7200,
    route_back: bool = True,
    cooldown_minutes: int = 120,
    max_runs_24h: int = 8,
    force: bool = False,
    dry_run: bool = False,
    workflows_dir: Optional[Path] = None,
) -> dict:
    """Validate guard rules and dispatch parallel GitHub Actions delivery engines."""
    if not items:
        return {"dispatched": False, "reason": "NO_ITEMS"}

    resolved_workflow = _workflow_for_repo(repo, workflow)
    wf_dir = workflows_dir or (Path(__file__).resolve().parents[1] / ".github" / "workflows")
    violations = actions_guard.check_workflow_files(wf_dir)
    if violations:
        return {"dispatched": False, "reason": "; ".join(violations)}

    selected = list(items)
    payload_b64 = encode_work_items(selected)
    while len(payload_b64) > MAX_INLINE_B64_CHARS and len(selected) > 1:
        selected.pop()
        payload_b64 = encode_work_items(selected)
    if len(payload_b64) > MAX_INLINE_B64_CHARS:
        return {"dispatched": False, "reason": "SINGLE_ITEM_EXCEEDS_WIRE_LIMIT",
                "payload_chars": len(payload_b64)}

    engine_count = max(1, min(4, int(engines), len(selected)))
    gh_env = _gh_env_for_repo(repo)

    if not dry_run:
        prev_gh_token = os.environ.get("GH_TOKEN")
        try:
            if gh_env and gh_env.get("GH_TOKEN"):
                os.environ["GH_TOKEN"] = gh_env["GH_TOKEN"]
            runs = actions_guard.fetch_recent_runs(repo)
        finally:
            if prev_gh_token is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = prev_gh_token
        verdict = actions_guard.evaluate_guard(
            runs, wf_dir, cooldown_minutes=cooldown_minutes,
            max_runs_24h=max_runs_24h, force=force,
        )
        if not verdict.get("allowed"):
            return {"dispatched": False, "reason": verdict.get("reason"), "guard": verdict}

    cmd = [
        "gh", "workflow", "run", resolved_workflow,
        "-R", repo, "--ref", ref,
        "-f", f"work_items_b64={payload_b64}",
        "-f", f"engines={engine_count}",
        "-f", f"limit={len(selected)}",
        "-f", f"delivery_seconds={max(60, int(delivery_seconds))}",
        "-f", f"route_back={'true' if route_back else 'false'}",
        "-f", f"cooldown_minutes={int(cooldown_minutes)}",
        "-f", f"max_runs_24h={int(max_runs_24h)}",
        "-f", f"force_bypass_cooldown={'true' if force else 'false'}",
    ]
    if dry_run:
        return {
            "dispatched": False,
            "dry_run": True,
            "items": len(selected),
            "engines": engine_count,
            "payload_chars": len(payload_b64),
            "repo": repo,
            "workflow": resolved_workflow,
        }

    done = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60, env=gh_env)
    if done.returncode != 0:
        return {
            "dispatched": False,
            "reason": (done.stderr or done.stdout or "gh workflow run failed").strip()[:400],
            "items": len(selected),
            "engines": engine_count,
        }
    return {
        "dispatched": True,
        "repo": repo,
        "workflow": resolved_workflow,
        "items": len(selected),
        "dropped_for_size": len(items) - len(selected),
        "engines": engine_count,
        "payload_chars": len(payload_b64),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-items", type=Path, help="Path to scout work-items.jsonl")
    parser.add_argument("--issue", action="append", default=[],
                        help="GitHub issue URL or owner/repo#number (repeatable; skips heavy packaging)")
    parser.add_argument("--amount", type=float, default=0.0, help="Stated bounty USD for --issue mode")
    parser.add_argument("--payer", default="", help="Payer/platform name for --issue mode")
    parser.add_argument("--quote", default="", help="Payout/reward quote for --issue mode")
    parser.add_argument("--rail", default="crypto", help="Payment rail for --issue mode (default: crypto)")
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--engines", type=int, default=4)
    parser.add_argument("--delivery-seconds", type=int, default=7200)
    parser.add_argument("--no-route-back", action="store_true")
    parser.add_argument("--cooldown-minutes", type=int, default=120)
    parser.add_argument("--max-runs-24h", type=int, default=8)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if not args.work_items and not args.issue:
        parser.error("Provide --work-items or at least one --issue")

    items: List[dict] = []
    if args.work_items:
        items.extend(load_work_items(args.work_items))
    for ref in args.issue:
        items.append(
            build_github_issue_item(
                ref,
                amount_usd=args.amount,
                payer=args.payer,
                quote=args.quote,
                rail=args.rail,
            )
        )
    result = transmit(
        items,
        repo=args.repo,
        engines=args.engines,
        delivery_seconds=args.delivery_seconds,
        route_back=not args.no_route_back,
        cooldown_minutes=args.cooldown_minutes,
        max_runs_24h=args.max_runs_24h,
        force=args.force,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if (result.get("dispatched") or result.get("dry_run")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
