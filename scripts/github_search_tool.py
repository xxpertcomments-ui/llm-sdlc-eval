#!/usr/bin/env python3
"""GitHub Search Tool for Entry Door Scout.

Executes rate-paced, authenticated, open-ended searches on GitHub issues across
strategic commercial discovery lanes (founder, programs, cash, foundations, broad).
Coordinates search-tool processes on this machine. GitHub may still rate-limit requests.
Optional filtering is available, but unfiltered results are the default.
Returns structured JSON containing title, url, repo, comments, labels, and body snippets.
"""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
import urllib.parse

MIN_INTERVAL_SECONDS = 2.0  # Safe pacing: max 30 req/min
_LAST_REQUEST_TIMESTAMP = 0.0
SHARED_INTERVAL_SECONDS = 3.0
# A fixed cooldown does not prove compliance: GitHub sometimes sends a longer server-provided
# retry or reset time, and a secondary limit can arrive even with three-second spacing. When
# GitHub's own guidance is readable the wait is taken from it, clamped to a bound so an
# enclosing job timeout still applies. Measured 2026-11-12 (local scout run): a secondary
# limit was served to five spaced queries and the fixed 60s wait was not what the server asked.
RATE_LIMIT_COOLDOWN_SECONDS = 60.0        # fallback when no server guidance is readable
SEARCH_COOLDOWN_MAX_SECONDS = float(os.environ.get('GITHUB_SEARCH_COOLDOWN_MAX_SECONDS', '180'))
RATE_LIMIT_MAX_ATTEMPTS = int(os.environ.get('GITHUB_SEARCH_RATE_ATTEMPTS', '3'))
RATE_STATE_PATH = Path(os.environ.get(
    'GITHUB_SEARCH_RATE_STATE', str(Path(tempfile.gettempdir()) / 'bounty-github-search-rate.sqlite3')))

# Known synthetic test farms, aggregator mirrors, and honeypot orgs
KNOWN_EXCLUDED_REPO_PREFIXES: Set[str] = {
    "ies-boilerroom",
    "zhangjiayang6835-cyber",
    "wholetroutmedia",
    "subham12556",
    "varun3ware",
    "eval-runner",
    "securesbananalabs",
}

# Known honeypot / disclaimer phrases that disqualify an issue as a human deliverable
KNOWN_HONEYPOT_PHRASES: List[str] = [
    "automated ci conformance mirror notice",
    "automated ci regression mirror notice",
    "manual pull requests from human engineers are not reviewed on this mirror",
    "no real money is paid in this demo",
    "bot-trap",
    "canary bait",
]

# Strategic Commercial Discovery Lanes
LANE_QUERIES: Dict[str, List[str]] = {
    "founder": [
        'is:issue is:open "willing to pay" ("$" OR "USD") comments:0..5 sort:updated-desc',
        'is:issue is:open "budget of" ("$" OR "USD") comments:0..5 sort:updated-desc',
        'is:issue is:open "paying $" no:assignee comments:0..5 sort:updated-desc',
        'is:issue is:open "reward for" ("$" OR "USD" OR "fix") no:assignee comments:0..5 sort:updated-desc',
        'is:issue is:open "paid bounty" ("$" OR "USD") no:assignee sort:created-desc',
    ],
    "programs": [
        'is:issue is:open "algora.io" sort:created-desc',
        'is:issue is:open "polar.sh" ("pledged" OR "bounty") sort:created-desc',
        'is:issue is:open "opire" ("bounty" OR "reward") sort:created-desc',
        'is:issue is:open "devpool" ("USD" OR "price") sort:created-desc',
        'is:issue is:open "bountycaster" sort:created-desc',
    ],
    "cash": [
        'is:issue is:open ("$100" OR "$150" OR "$200" OR "$250" OR "$500") "bounty" comments:0..5 sort:updated-desc',
        'is:issue is:open "USDC" ("bounty" OR "reward" OR "escrow") no:assignee comments:0..5 sort:updated-desc',
        'is:issue is:open ("$50" OR "$75" OR "$100") label:bounty no:assignee comments:0..5 sort:created-desc',
        'is:issue is:open "bounty" ("USDT" OR "DAI" OR "SOL") no:assignee sort:updated-desc',
    ],
    "foundations": [
        'is:issue is:open label:bounty org:ethereum OR org:solana-labs OR org:hyperledger OR org:paritytech',
        'is:issue is:open label:bounty org:protocol OR org:ipfs OR org:libp2p OR org:filecoin-project',
        'is:issue is:open label:bounty org:sigstore OR org:cncf OR org:openssf OR org:rust-lang',
    ],
}


def _pace_request() -> None:
    """Enforces minimum interval between consecutive search requests."""
    global _LAST_REQUEST_TIMESTAMP
    elapsed = time.time() - _LAST_REQUEST_TIMESTAMP
    if elapsed < MIN_INTERVAL_SECONDS:
        time.sleep(MIN_INTERVAL_SECONDS - elapsed)
    _LAST_REQUEST_TIMESTAMP = time.time()


def _shared_search_slot() -> Optional[str]:
    """Serialize local tool starts; do not send requests during a known cooldown."""
    try:
        with closing(sqlite3.connect(str(RATE_STATE_PATH), timeout=40, isolation_level=None)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS search_rate (id INTEGER PRIMARY KEY, last REAL, cooldown REAL)')
            while True:
                db.execute('BEGIN IMMEDIATE')
                db.execute('INSERT OR IGNORE INTO search_rate VALUES (1, 0, 0)')
                last, cooldown = db.execute('SELECT last, cooldown FROM search_rate WHERE id=1').fetchone()
                now = time.time()
                delay = max(cooldown, last + SHARED_INTERVAL_SECONDS) - now
                if delay <= 0:
                    db.execute('UPDATE search_rate SET last=? WHERE id=1', (now,))
                    db.commit()
                    break
                db.commit()
                if cooldown > now:
                    print(f'GitHub search cooldown: waiting {delay:.1f}s', file=sys.stderr, flush=True)
                time.sleep(delay)
    except (OSError, sqlite3.Error) as error:
        return f'GitHub search rate coordinator failed: {error}'
    return None


def _record_rate_limit(until: Optional[float] = None) -> None:
    # closing() is required: the connection context manager commits but does not close,
    # and an unclosed handle keeps the shared state file locked on Windows.
    with closing(sqlite3.connect(str(RATE_STATE_PATH), timeout=40)) as db:
        db.execute('UPDATE search_rate SET cooldown=MAX(cooldown, ?) WHERE id=1',
                   (until if until is not None else time.time() + RATE_LIMIT_COOLDOWN_SECONDS,))
        db.commit()


def _github_search_reset_wait() -> Dict[str, Any]:
    """How long GitHub itself says the search quota needs, read without spending quota.

    ``gh api rate_limit`` is free, and its ``resources.search.reset`` is the server's own
    answer rather than our guess. The wait is clamped: an unbounded server wait would let a
    scout sit past its enclosing job timeout, and a job that dies on a wait is an execution
    failure the operator must be able to see.
    """
    guidance = {"waited_seconds": RATE_LIMIT_COOLDOWN_SECONDS, "source": "fallback_constant",
                "reset_at": None}
    try:
        proc = subprocess.run(["gh", "api", "rate_limit"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, timeout=30,
                              encoding="utf-8", errors="replace")
        if proc.returncode == 0:
            document = json.loads(proc.stdout)
            reset = (((document.get("resources") or {}).get("search") or {}).get("reset"))
            if isinstance(reset, (int, float)):
                wait = max(0.0, float(reset) - time.time() + 2.0)
                guidance = {"waited_seconds": min(wait, SEARCH_COOLDOWN_MAX_SECONDS),
                            "source": "rate_limit_endpoint",
                            "reset_at": datetime.fromtimestamp(float(reset), timezone.utc).isoformat(),
                            "unclamped_seconds": round(wait, 1),
                            "clamped_to": SEARCH_COOLDOWN_MAX_SECONDS if wait > SEARCH_COOLDOWN_MAX_SECONDS else None}
    except Exception as exc:  # unreadable guidance must not kill the retry path
        guidance["source"] = "guidance_unreadable"
        guidance["diagnostic"] = str(exc)[:200]
    return guidance


def is_honeypot_lead(repo: str, body: str, title: str = "") -> bool:
    """Checks whether an issue originates from a known honeypot, synthetic mirror, or demo trap."""
    repo_lower = repo.lower()
    for prefix in KNOWN_EXCLUDED_REPO_PREFIXES:
        if repo_lower == prefix or repo_lower.startswith(prefix + "/"):
            return True

    text_to_check = (body + " " + title).lower()
    for phrase in KNOWN_HONEYPOT_PHRASES:
        if phrase in text_to_check:
            return True

    return False


def search_github_issues(
    query: str,
    per_page: int = 20,
    page: int = 1,
    max_results: Optional[int] = None,
    filter_honeypots: bool = False,
) -> Dict[str, Any]:
    """Executes a search query against GitHub Issues API using gh CLI or token."""
    # Clean query
    query = query.strip()
    if not query:
        return {"success": False, "error": "Query cannot be empty", "items": []}

    # Ensure is:issue is present if not specified
    if "is:issue" not in query and "is:pr" not in query:
        query = f"is:issue {query}"
        
    encoded_query = urllib.parse.quote(query)
    endpoint = f"/search/issues?q={encoded_query}&per_page={min(per_page, 100)}&page={page}"

    cmd = ["gh", "api", endpoint]
    rate_events: List[Dict[str, Any]] = []
    attempts = 0

    while True:
        rate_error = _shared_search_slot()
        if rate_error:
            return {"success": False, "error": rate_error, "items": [], "rate_events": rate_events}
        try:
            proc = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                encoding="utf-8", errors="replace", timeout=30,
            )
        except Exception as exc:
            return {"success": False, "error": str(exc), "items": [], "rate_events": rate_events}
        if proc.returncode == 0:
            break
        err = proc.stderr.strip()
        if 'rate limit' not in err.lower():
            return {"success": False, "error": err, "items": [], "rate_events": rate_events}
        # GitHub answered with a quota verdict, not a search verdict. Wait what the server
        # asks, then retry the same query. A limit that outlives the attempt budget is an
        # execution failure and is reported as one -- never as a zero-result answer.
        attempts += 1
        if attempts > RATE_LIMIT_MAX_ATTEMPTS:
            return {"success": False,
                    "error": f"{err} (execution failure: {attempts} rate-limited attempts; "
                             f"this query was not answered, it was throttled)",
                    "items": [], "rate_events": rate_events}
        guidance = _github_search_reset_wait()
        wait = float(guidance.get("waited_seconds", RATE_LIMIT_COOLDOWN_SECONDS))
        event = {"event": "github_search_rate_limit", "at": datetime.now(timezone.utc).isoformat(),
                 "attempt": attempts,
                 "query": query, "diagnostic": err[:300], **guidance}
        rate_events.append(event)
        try:
            _record_rate_limit(time.time() + wait)
        except (OSError, sqlite3.Error) as error:
            return {"success": False, "error": f'{err} (cooldown could not be saved: {error})',
                    "items": [], "rate_events": rate_events}
        print(f'GitHub rate limit received (attempt {attempts}); waiting {wait:.1f}s '
              f'[{guidance.get("source")}] before retrying this query.', file=sys.stderr, flush=True)
        time.sleep(wait)

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {"success": False, "error": f"Invalid JSON response: {exc}", "items": []}

    total_count = data.get("total_count", 0)
    raw_items = data.get("items", [])
    
    items = []
    filtered_count = 0
    
    for item in raw_items:
        # Extract repo from repository_url: https://api.github.com/repos/owner/repo
        repo_url = item.get("repository_url", "")
        repo = "/".join(repo_url.split("/")[-2:]) if repo_url else ""
        
        body = item.get("body") or ""
        title = item.get("title", "")
        
        # Apply honeypot & trap filter
        if filter_honeypots and is_honeypot_lead(repo, body, title):
            filtered_count += 1
            continue
        
        labels = [l.get("name", "") for l in item.get("labels", []) if isinstance(l, dict)]
        body_snippet = body[:500].replace("\r\n", "\n")
        user = item.get("user") or {}
        author = user.get("login", "")
        
        items.append({
            "title": title,
            "url": item.get("html_url", ""),
            "repo": repo,
            "number": item.get("number"),
            "author": author,
            "author_association": item.get("author_association", ""),
            "state": item.get("state", ""),
            "comments": item.get("comments", 0),
            "created_at": item.get("created_at", ""),
            "updated_at": item.get("updated_at", ""),
            "labels": labels,
            "body_snippet": body_snippet,
        })
        
        if max_results and len(items) >= max_results:
            break

    return {
        "success": True,
        "query": query,
        "total_count": total_count,
        "incomplete_results": data.get("incomplete_results", False),
        "raw_returned_count": len(raw_items),
        "returned_count": len(items),
        "filtered_honeypots_count": filtered_count,
        "page": page,
        "rate_events": rate_events,
        "items": items,
    }


def execute_lane_discovery(
    lane: str = "broad",
    max_per_query: int = 10,
    filter_honeypots: bool = False,
    pages: int = 1,
) -> Dict[str, Any]:
    """Executes search queries for a designated commercial discovery lane or broad sweep.

    ``pages`` walks several result pages per query. One page is a slice, not the market: the
    founder lane alone reports tens of thousands of matches while a single page shows twenty
    of them, so a one-page sweep is a sample the door must not mistake for the search space.
    """
    if lane == "broad":
        # Cross-lane comprehensive roster
        queries = [
            # Founder / startup direct commitments
            'is:issue is:open "willing to pay" ("$" OR "USD") comments:0..5 sort:updated-desc',
            'is:issue is:open "budget of" ("$" OR "USD") comments:0..5 sort:updated-desc',
            # Bounty platforms with live pledges
            'is:issue is:open "polar.sh" ("pledged" OR "bounty") sort:created-desc',
            'is:issue is:open "algora.io" sort:created-desc',
            # Hard cash & USDC escrow
            'is:issue is:open ("$100" OR "$200" OR "$250" OR "$500") "bounty" comments:0..5 sort:updated-desc',
            'is:issue is:open "USDC" ("bounty" OR "escrow") no:assignee comments:0..5 sort:updated-desc',
            # Unassigned bounties
            'is:issue is:open label:bounty no:assignee comments:0..5 sort:created-desc',
            # High-trust foundation bounties
            'is:issue is:open label:bounty org:ethereum OR org:solana-labs OR org:hyperledger OR org:paritytech',
        ]
    elif lane in LANE_QUERIES:
        queries = LANE_QUERIES[lane]
    else:
        raise ValueError(f"Unknown discovery lane '{lane}'. Choose from: {list(LANE_QUERIES.keys()) + ['broad']}")

    seen_urls = set()
    aggregated_items = []
    receipts = []
    total_honeypots_filtered = 0
    rate_limited = False

    for q in queries:
        query_receipts = []
        for page in range(1, max(1, pages) + 1):
            res = search_github_issues(
                q,
                per_page=max_per_query,
                page=page,
                max_results=max_per_query,
                filter_honeypots=filter_honeypots,
            )
            total_honeypots_filtered += res.get("filtered_honeypots_count", 0)
            query_receipts.append({
                "page": page,
                "success": res.get("success"),
                "returned": res.get("returned_count", 0),
                "raw_returned_count": res.get("raw_returned_count", 0),
                "honeypots_filtered": res.get("filtered_honeypots_count", 0),
                "error": res.get("error"),
                "incomplete_results": res.get("incomplete_results"),
                "rate_events": res.get("rate_events") or [],
            })
            for item in res.get("items", []):
                url = item.get("url")
                if url and url not in seen_urls:
                    seen_urls.add(url)
                    aggregated_items.append(item)
            if not res.get("items") or not res.get("success"):
                # An empty page is the end of this query's results; a failed page stops it.
                if any(term in str(res.get("error", "")).lower()
                       for term in ("rate limit", "cooldown")):
                    rate_limited = True
                break
        receipts.append({"query": q, "pages_executed": len(query_receipts),
                         "query_receipts": query_receipts,
                         "success": all(p["success"] for p in query_receipts)})
        # GitHub asks clients to stop rather than repeatedly retry a rate limit.
        if rate_limited:
            break
                
    return {
        "success": all(receipt["success"] for receipt in receipts),
        "lane": lane,
        "mode": f"{lane}_discovery",
        "unique_candidates_found": len(aggregated_items),
        "total_honeypots_filtered": total_honeypots_filtered,
        "queries_executed": len(receipts),
        "queries_planned": len(queries),
        "pages_per_query": max(1, pages),
        "query_receipts": receipts,
        "candidates": aggregated_items,
    }


def execute_broad_discovery(max_per_query: int = 10, pages: int = 1) -> Dict[str, Any]:
    """Backward compatible wrapper for execute_lane_discovery('broad')."""
    return execute_lane_discovery(lane="broad", max_per_query=max_per_query, pages=pages)


def main():
    # Results routinely carry non-ASCII (emoji titles, currency symbols) and this runs on a
    # Windows console whose codepage cannot encode them: printing the JSON crashed the whole
    # tool, intermittently, whenever a page happened to contain one. Measured 2026-11-12:
    # `print(output_str)` raised and the run exited 1 with a partial receipt. Make the
    # stream safe instead of hoping the page is ASCII.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(description="GitHub Search Tool for Bounty Scout")
    parser.add_argument("--query", "-q", type=str, help="GitHub search query string")
    parser.add_argument(
        "--lane", "-l",
        choices=["founder", "programs", "cash", "foundations", "broad"],
        default=None,
        help="Strategic commercial discovery lane",
    )
    parser.add_argument("--broad", "-b", action="store_true", help="Run broad open-ended discovery across top patterns")
    parser.add_argument("--limit", type=int, default=20, help="Max results per search")
    parser.add_argument("--pages", type=int, default=1, help="Result pages to walk per query")
    parser.add_argument("--page", "-p", type=int, default=1, help="Page number")
    parser.add_argument("--no-filter", action="store_true", help="Disable honeypot/trap filtering")
    parser.add_argument("--filter-honeypots", action="store_true", help="Opt in to the static honeypot filter")
    parser.add_argument("--output", "-o", type=str, help="Output path to save JSON results")
    args = parser.parse_args()

    filter_honeypots = args.filter_honeypots and not args.no_filter

    if args.lane:
        result = execute_lane_discovery(lane=args.lane, max_per_query=args.limit, filter_honeypots=filter_honeypots, pages=args.pages)
    elif args.broad:
        result = execute_lane_discovery(lane="broad", max_per_query=args.limit, filter_honeypots=filter_honeypots, pages=args.pages)
    elif args.query:
        result = search_github_issues(
            args.query,
            per_page=args.limit,
            page=args.page,
            max_results=args.limit,
            filter_honeypots=filter_honeypots,
        )
    else:
        parser.print_help()
        sys.exit(1)

    output_str = json.dumps(result, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(output_str, encoding="utf-8")
        print(f"Results written to {args.output}")
    else:
        print(output_str)
    if not result.get("success"):
        sys.exit(1)


if __name__ == "__main__":
    main()
