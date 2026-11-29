"""Read-only four-lane search coverage. Raw hits are NEVER admissions.

Fresh and unrestricted-age searches alternate. Comment counts are metadata, not PR counts.
The existing model, commercial review and admission verifier still own every decision.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

LANES = ("founder", "programs", "startup", "normal")

TRAP_REPOS = {
    "bot-trap", "ies-boilerroom", "wholetroutmedia", "bounty-plaza", "loadertest",
    "zhangjiayang", "phankhoa95", "andrewsiah", "hanzoai", "feiskyer",
    "expensify", "securebananalabs", "spectral-finance", "nexaitechau",
    "relayhop", "sn-monetization-runtime", "misakanet", "ikalus1988",
    "oss-bot-trap-benchmark", "mcpso", "noktadev", "rodrigompy",
    "omarsoufiane", "crystal-pdf", "oss-hunter-livefire", "homelab-stack", "spaceapp",
    "alfrexo", "zio-archive", "scibase", "trauma-station", "scottcjn",
    "indigazul", "auscaster", "valencialim", "aadarwal", "bitcoindefi",
    "zhangjiayang6835-cyber", "clankernation", "perria080925-bot",
    "aritomas3123-boop", "rohank143", "dev-kp-eloper", "farmmer938-lgtm",
    "rroland10", "paraspell", "the3kingleo", "the3kingleo-cmyk"
}

PLATFORM_KEYWORDS = ("algora", "polar.sh", "opire", "bountyhub", "issuehunt", "open collective")


def extract_reward(text: str) -> tuple[float, str] | None:
    """Extract explicit USD or stablecoin reward >= 50 and surrounding quote sentence."""
    if not text:
        return None
    sentences = re.split(r"[\r\n]+|(?<=[^\d])\.(?:\s+|$)", text)
    for s in sentences:
        s_clean = s.strip()
        if not s_clean:
            continue
        match = re.search(r"\$(\d+(?:,\d+)*(?:\.\d+)?)", s_clean)
        if not match:
            match = re.search(r"(?:USD|USDC|USDT)\s*(\d+(?:,\d+)*(?:\.\d+)?)", s_clean, re.I)
        if not match:
            match = re.search(r"(\d+(?:,\d+)*(?:\.\d+)?)\s*(?:USD|USDC|USDT)", s_clean, re.I)
        if match:
            try:
                val = float(match.group(1).replace(",", ""))
                if val >= 50.0:
                    s_lower = s_clean.lower()
                    if any(w in s_lower for w in ["bounty", "reward", "pay", "grant", "fund", "prize", "offer", "escrow", "usdc", "usd"]) or any(p in s_lower for p in PLATFORM_KEYWORDS):
                        return val, s_clean
            except ValueError:
                pass
    return None


def fetch_issue_comments(repo: str, issue: int, timeout: int = 10) -> list[dict]:
    environment = dict(os.environ)
    if environment.get("GH_DISCOVERY_TOKEN"):
        environment["GH_TOKEN"] = environment["GH_DISCOVERY_TOKEN"]
    try:
        result = subprocess.run(
            ["gh", "api", "-X", "GET", f"repos/{repo}/issues/{issue}/comments",
             "-f", "per_page=30", "-f", "sort=created", "-f", "direction=desc"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=environment,
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return []


def rank_candidates(raw_candidates: list[dict], max_leads: int = 50, comments_fetcher=None) -> list[dict]:
    """Deterministically pre-rank and filter raw hits into high-conviction shortlist leads."""
    leads = []
    seen = set()
    seen_scopes = set()
    from cline_entry_door import FUNDING_WITHDRAWN_RE
    fetcher = comments_fetcher or (fetch_issue_comments if not os.environ.get("UNITTEST_NO_NETWORK") else (lambda r, i: []))
    comments_checked = 0
    repo_comments_checked = {}
    # Funnel instrumentation (2026-11-12): the synthetic flood measured where the walk actually
    # dies - the lead cap. `len(leads) >= max_leads` breaks the loop at the 50th bait row,
    # leaving 156 of 206 candidates unconsidered and the 80-check comment budget untouched
    # (comment_checks=50, budget_exhausted_at=null). No ordering fix can be judged on an
    # invented flood, so record where a real census dies.
    funnel = {"raw_in": len(raw_candidates), "leads": 0, "comment_checks": 0,
              "candidates_considered": 0, "unconsidered_at_break": 0,
              "lead_cap_hit_at": None, "budget_exhausted_at": None,
              "repos_with_checks": 0, "trap_dropped": 0, "dedupe_dropped": 0,
              "scope_dupe_dropped": 0, "assigned_dropped": 0,
              "comment_ceiling_dropped": 0, "date_dropped": 0,
              "withdrawn_dropped": 0, "hardware_dropped": 0}

    def _rank_priority(item):
        comm = int(item.get("comments_count") or 0)
        is_plat = item.get("is_platform") or any(
            any(k in q.lower() for k in ["algora", "polar", "opire", "bountyhub", "issuehunt"])
            for q in item.get("source_lanes", [])
        )
        t = str(item.get("title") or "")
        b = str(item.get("body") or "")
        is_digest = any(k in t.lower() or k in b[:300].lower() for k in ["daily", "digest", "newsletter", "weekly", "news summary"])

        # Bucket 0: Low-comment platform bounties (1-25 comments) - verified bot escrows, uncontested
        if is_plat and 1 <= comm <= 25:
            return 0, comm
        # Bucket 1: Moderate-comment platform bounties (26-60 comments)
        if is_plat and 26 <= comm <= 60:
            return 1, comm
        # Bucket 2: Non-digest title/body dollar mentions
        if not is_digest and (extract_reward(t) or extract_reward(b)):
            return 2, comm
        # Bucket 3: Everything else
        return 3, comm

    sorted_candidates = sorted(raw_candidates, key=_rank_priority)

    for item in sorted_candidates:
        funnel["candidates_considered"] += 1
        repo = str(item.get("repo") or "").strip()
        issue = item.get("issue")
        if not repo or not issue:
            continue
        repo_lower = repo.lower()
        if any(trap in repo_lower for trap in TRAP_REPOS):
            funnel["trap_dropped"] += 1
            continue
        key = (repo_lower, issue)
        if key in seen:
            funnel["dedupe_dropped"] += 1
            continue
        title = str(item.get("title") or "")
        title_lower = title.lower()
        scope_key = (repo_lower, title_lower.strip())
        if scope_key in seen_scopes:
            funnel["scope_dupe_dropped"] += 1
            continue
        if item.get("assignees"):
            funnel["assigned_dropped"] += 1
            continue

        comments = int(item.get("comments_count") or 0)
        is_platform = item.get("is_platform") or any(
            any(k in q.lower() for k in ["algora", "polar", "opire", "bountyhub", "in:comments"])
            for q in item.get("source_lanes", [])
        )
        # Platform issues accumulate automated reminders and claims over time;
        # Baba's Law 89 measures competition by open PRs (>=3 open PRs), not comment counts.
        max_comments = 60 if is_platform else 20
        if comments > max_comments:
            funnel["comment_ceiling_dropped"] += 1
            continue

        created_at = str(item.get("created_at") or "")
        updated_at = str(item.get("updated_at") or "")
        latest_date = max(created_at, updated_at)
        if latest_date and latest_date < "2026-08-01":
            funnel["date_dropped"] += 1
            continue
        body = str(item.get("body") or "")
        body_lower = body.lower()
        if FUNDING_WITHDRAWN_RE.search(title) or FUNDING_WITHDRAWN_RE.search(body):
            funnel["withdrawn_dropped"] += 1
            continue
        if any(hw in title_lower or hw in body_lower for hw in [
            "ryzen ai", "rog ally", "apple silicon", "strix point", "radeon 890m",
            "physical device", "hardware test rig", "device flashing"
        ]):
            funnel["hardware_dropped"] += 1
            continue

        funding_payer = None
        funding_url = None
        extracted = extract_reward(title) or extract_reward(body)

        # If title/body did not contain reward amount, inspect bot/maintainer comments for platform candidates
        # Enforce per-repository check cap (max 2 per repo) to prevent flooding, and check up to 80 platform candidates
        if not extracted and comments > 0 and (is_platform or comments_fetcher is not None) and comments_checked < 80:
            if repo_comments_checked.get(repo_lower, 0) >= 2:
                if comments_checked >= 80:
                    funnel["budget_exhausted_at"] = f"{repo}#{issue} (per-repo cap, budget spent)"
                continue
            repo_comments_checked[repo_lower] = repo_comments_checked.get(repo_lower, 0) + 1
            try:
                comments_checked += 1
                funnel["comment_checks"] = comments_checked
                comments_list = fetcher(repo, issue)
                # First check if funding was withdrawn in any comment
                withdrawn = False
                for c in comments_list:
                    cb = str(c.get("body") or "")
                    if FUNDING_WITHDRAWN_RE.search(cb):
                        withdrawn = True
                        break
                if withdrawn:
                    continue
                # Extract reward from comments (prioritizing known bot authors or reward keywords)
                for c in comments_list:
                    cb = str(c.get("body") or "")
                    cu = str((c.get("user") or {}).get("login") or "").lower()
                    if any(b in cu for b in ["algora", "polar", "opire", "bountyhub"]) or "$" in cb or "usd" in cb.lower():
                        c_extracted = extract_reward(cb)
                        if c_extracted:
                            extracted = c_extracted
                            funding_payer = cu
                            funding_url = c.get("html_url")
                            break
            except Exception:
                pass

        if not extracted:
            if comments > 0 and (is_platform or comments_fetcher is not None) and comments_checked >= 80:
                funnel["budget_exhausted_at"] = f"{repo}#{issue} (no budget left for its comment)"
            continue
        val, quote = extracted
        seen.add(key)
        seen_scopes.add(scope_key)
        lead = {
            "repo": repo,
            "issue": issue,
            "title": title,
            "url": item.get("url") or f"https://github.com/{repo}/issues/{issue}",
            "created_at": created_at,
            "updated_at": updated_at,
            "comments_count": comments,
            "reward_usd": val,
            "reward_quote": quote,
            "scope_quote": title,
            "is_code_task": True,
            "lane": (item.get("source_lanes") or ["programs"])[0],
            "why_now": f"Candidate reward mention on {repo} (${val:.0f} USD)"
        }
        if funding_payer:
            lead["funding"] = {
                "amount": str(int(val) if val == int(val) else val),
                "currency": "USD",
                "payer": funding_payer,
                "source_url": funding_url or f"https://github.com/{repo}/issues/{issue}"
            }
        leads.append(lead)
        if len(leads) >= max_leads:
            funnel["lead_cap_hit_at"] = f"{repo}#{issue}"
            break
    funnel["leads"] = len(leads)
    funnel["repos_with_checks"] = len(repo_comments_checked)
    funnel["unconsidered_at_break"] = funnel["raw_in"] - funnel["candidates_considered"]
    drops = ("trap_dropped", "dedupe_dropped", "scope_dupe_dropped", "assigned_dropped",
             "comment_ceiling_dropped", "date_dropped", "withdrawn_dropped", "hardware_dropped")
    funnel["after_filters"] = funnel["candidates_considered"] - sum(funnel[k] for k in drops)
    leads.sort(key=lambda x: (-x["reward_usd"], x["comments_count"], str(x.get("created_at") or "")))
    if os.environ.get("BOUNTY_FUNNEL_LOG"):
        path = Path(os.environ["BOUNTY_FUNNEL_LOG"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(funnel) + "\n")
    return leads[:max_leads]


def plan(document, *, now=None, per_lane=24, cursors=None, next_modes=None):
    from actions_dispatch import build_issue_search_queries, _search_atoms, SEARCH_QUALIFIERS
    now = now or datetime.now(timezone.utc)
    fresh = (now - timedelta(days=45)).strftime("%Y-%m-%d")
    exclusions = []
    exclusion_file = Path(__file__).with_name("discovery_exclusions.json")
    if exclusion_file.exists():
        import re
        for decision in json.loads(exclusion_file.read_text(encoding="utf-8")).get("decisions", []):
            repo = decision.get("repo", "")
            reviewed = datetime.fromisoformat(decision["reviewed_at"])
            if (re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
                    and decision.get("source_url", "").startswith("https://github.com/" + repo + "/issues/")
                    and decision.get("quote") and timedelta(0) <= now - reviewed <= timedelta(days=decision["expires_days"])):
                exclusions.append("-repo:" + repo)
    cursors = cursors or {}
    next_modes = next_modes or {}
    selected_modes = {}
    rows = {}
    for lane in LANES:
        pool = []
        for expression in document.get(lane, []):
            pool.extend(build_issue_search_queries(expression))
        pool = list(dict.fromkeys(pool))
        if not pool:
            continue
        start = int(cursors.get(lane, 0))
        for offset in range(min(per_lane, len(pool))):
            query = pool[(start + offset) % len(pool)]
            base_id = hashlib.sha256(query.encode()).hexdigest()[:16]
            mode = selected_modes.setdefault(base_id, next_modes.get(
                base_id, "recent" if offset % 2 == 0 else "age_recovery"))
            is_platform_query = any(k in query.lower() for k in ["algora", "polar", "opire", "bountyhub", "in:comments"])
            if mode == "recent":
                query += " updated:>=" + fresh
                # Only add created:>= for non-platform queries. Bounties are attached to existing issues!
                if not is_platform_query:
                    query += " created:>=" + fresh
            else:
                # A linked CLOSED attempt is not current competition. The verifier checks open PRs.
                conservative = {"-linked:pr"} | {q for q in SEARCH_QUALIFIERS if q.startswith("-label:")}
                query = " ".join(atom for atom in _search_atoms(query) if atom not in conservative)
            if is_platform_query and "-linked:pr" in query:
                # -linked:pr combined with bot commenter queries causes 0-yield GitHub API search collision
                query = " ".join(atom for atom in _search_atoms(query) if atom != "-linked:pr")
            query += " " + " ".join(exclusions)
            key = hashlib.sha256(query.encode()).hexdigest()[:16]
            row = rows.setdefault(key, {"id": key, "base_id": base_id, "query": query, "mode": mode, "lanes": [], "slot": offset})
            row["slot"] = min(row["slot"], offset)
            if lane not in row["lanes"]:
                row["lanes"].append(lane)
    return sorted(rows.values(), key=lambda row: (row["slot"], min(LANES.index(lane) for lane in row["lanes"])))


def github_search(query, timeout, *, page=1):
    environment = dict(os.environ)
    if environment.get("GH_DISCOVERY_TOKEN"):
        environment["GH_TOKEN"] = environment["GH_DISCOVERY_TOKEN"]
    result = subprocess.run(
        ["gh", "api", "-X", "GET", "search/issues", "-f", "q=" + query,
         "-f", "per_page=20", "-f", "page=" + str(page), "-f", "sort=updated", "-f", "order=desc"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=environment,
    )
    if result.returncode:
        detail = result.stderr or result.stdout
        try:
            error = json.loads(result.stdout)
            detail += " " + "; ".join(str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in error.get("errors", []))
        except (ValueError, TypeError):
            pass
        raise RuntimeError(detail[-500:])
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("Search did not return an issue-search payload")
    return data


def sweep(document, output, state_dir, *, per_lane=24, budget=420, search=github_search,
          pause=time.sleep, clock=time.monotonic, comments_fetcher=None):
    output, state_dir = Path(output), Path(state_dir)
    output.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    cursor_path = state_dir / "coverage-cursor.json"
    cursors = json.loads(cursor_path.read_text(encoding="utf-8")) if cursor_path.exists() else {}
    modes_path, pages_path = state_dir / "coverage-modes.json", state_dir / "coverage-pages.json"
    modes = json.loads(modes_path.read_text(encoding="utf-8")) if modes_path.exists() else {}
    pages = json.loads(pages_path.read_text(encoding="utf-8")) if pages_path.exists() else {}
    queries = plan(document, per_lane=per_lane, cursors=cursors, next_modes=modes)
    report = {"run_id": os.environ.get("GITHUB_RUN_ID"), "planned": len(queries),
              "queries": [], "lanes": {lane: {"planned": sum(lane in q["lanes"] for q in queries), "completed": 0} for lane in LANES},
              "unique_candidates": 0, "admissions": "NOT EVALUATED", "coverage_complete": False}
    (output / "coverage-plan.json").write_text(json.dumps(queries, indent=2), encoding="utf-8")
    candidates = {}
    started = clock()
    next_call = started
    for query in queries:
        remaining = budget - (clock() - started)
        wait = max(0, next_call - clock())
        if remaining <= wait + 1:
            break
        if wait:
            pause(wait)
        next_call = clock() + 3.1  # Below GitHub's authenticated search bucket, no bursts.
        page = max(1, min(50, int(pages.get(query["id"], 1))))
        receipt = {**query, "page": page, "at": datetime.now(timezone.utc).isoformat()}
        try:
            timeout = min(20, max(1, budget - (clock() - started)))
            data = search(query["query"], timeout, **({"page": page} if page != 1 else {}))
            receipt.update(status="incomplete" if data.get("incomplete_results") else "complete",
                           total=data.get("total_count"), returned=len(data["items"]),
                           truncated=page > 1 or int(data.get("total_count") or 0) > len(data["items"]),
                           exceeds_search_ceiling=int(data.get("total_count") or 0) > 1000)
            if receipt["status"] == "complete":
                total = int(data.get("total_count") or 0)
                pages[query["id"]] = page + 1 if data["items"] and page * 20 < min(total, 1000) else 1
                modes[query["base_id"]] = "age_recovery" if query["mode"] == "recent" else "recent"
                # Retain completed progress even if the model or job dies later.
                pages_path.write_text(json.dumps(pages, indent=2), encoding="utf-8")
                modes_path.write_text(json.dumps(modes, indent=2), encoding="utf-8")
            for item in data["items"]:
                if item.get("pull_request") is not None or item.get("state", "open") != "open":
                    continue
                repo = str(item.get("repository_url", "")).removeprefix("https://api.github.com/repos/")
                number = item.get("number")
                if not repo or not isinstance(number, int):
                    continue
                key = repo.lower() + "#" + str(number)
                row = candidates.setdefault(key, {"repo": repo, "issue": number, "title": item.get("title"),
                    "body": item.get("body"), "url": item.get("html_url"), "comments_count": item.get("comments"),
                    "created_at": item.get("created_at"), "updated_at": item.get("updated_at"),
                    "assignees": item.get("assignees", []), "author_association": item.get("author_association"),
                    "source_lanes": [], "source_queries": []})
                row["source_lanes"] = sorted(set(row["source_lanes"] + query["lanes"]))
                if query["id"] not in row["source_queries"]:
                    row["source_queries"].append(query["id"])
                if any(m in query["query"].lower() for m in ["algora", "polar", "opire", "bountyhub", "issuehunt"]):
                    row["is_platform"] = True
        except Exception as error:
            receipt.update(status="error", error=str(error)[:500])
        report["queries"].append(receipt)
        for lane in query["lanes"]:
            report["lanes"][lane]["completed"] += receipt["status"] == "complete"
        report["unique_candidates"] = len(candidates)
        report["plan_complete"] = len(report["queries"]) == len(queries) and all(r["status"] == "complete" for r in report["queries"])
        report["coverage_complete"] = report["plan_complete"] and not any(r.get("truncated") for r in report["queries"])
        (output / "coverage-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        (output / "coverage-candidates.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in candidates.values()), encoding="utf-8")
        index_fields = ("repo", "issue", "title", "comments_count", "updated_at", "author_association", "source_lanes")
        (output / "coverage-index.jsonl").write_text("".join(json.dumps({k: r.get(k) for k in index_fields}, ensure_ascii=False) + "\n" for r in candidates.values()), encoding="utf-8")
        print(json.dumps({"phase": "SEARCH_COVERAGE", "queried": len(report["queries"]),
                          "planned": len(queries), "unique_candidates": len(candidates), "last_status": receipt["status"]}), flush=True)
    for lane in LANES:
        cursors[lane] = int(cursors.get(lane, 0)) + report["lanes"][lane]["completed"]
    cursor_path.write_text(json.dumps(cursors, indent=2), encoding="utf-8")
    report["budget_exhausted"] = len(report["queries"]) < len(queries)
    report["truncated_queries"] = sum(bool(r.get("truncated")) for r in report["queries"])
    ranked = rank_candidates(list(candidates.values()), comments_fetcher=comments_fetcher)
    (output / "pre-swept-candidates.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ranked), encoding="utf-8"
    )
    (output / "search-leads.json").write_text(
        json.dumps(ranked, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    report["ranked_leads"] = len(ranked)
    (output / "coverage-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--per-lane", type=int, default=24)
    parser.add_argument("--budget", type=int, default=420)
    parser.add_argument("--retain-for-agent", action="store_true",
                        help="Scout-invoked collection: retain source receipts under state-dir and copy them to out")
    args = parser.parse_args()
    if not 1 <= args.per_lane <= 24 or not 1 <= args.budget <= 600:
        parser.error("per-lane must be 1..24 and budget 1..600 seconds")
    if args.retain_for_agent:
        report = for_agent(args.out, args.state_dir, per_lane=args.per_lane, budget=args.budget)
        return 0 if report.get("coverage_complete") else 2
    document = json.loads(Path(__file__).with_name("bounty_queries.json").read_text(encoding="utf-8"))
    report = sweep(document, args.out, args.state_dir, per_lane=args.per_lane, budget=args.budget)
    return 0 if report.get("coverage_complete") else 2


def for_agent(workdir, state_root, *, per_lane=24, budget=420):
    """Retain the complete census outside the disposable agent workspace, then hand it copies."""
    import shutil
    resume = os.environ.get('BOUNTY_RESUME_COVERAGE_RUN', '').strip()
    if resume:
        import re
        if not re.fullmatch(r'[0-9]{1,20}', resume):
            raise ValueError('Invalid retained coverage run identity')
        retained = Path(state_root) / 'search-coverage' / resume
        names = ('coverage-plan.json', 'coverage-report.json', 'coverage-candidates.jsonl', 'coverage-index.jsonl')
        if any(not (retained / name).is_file() or (retained / name).is_symlink() for name in names):
            raise ValueError('Retained coverage unavailable for run ' + resume + '; unrestricted restart refused')
        report = json.loads((retained / 'coverage-report.json').read_text(encoding='utf-8'))
        if str(report.get('run_id')) != resume:
            raise ValueError('Retained coverage identity mismatch')
        receipt = {'source_run': resume, 'repair_revision': os.environ.get('GITHUB_SHA'),
                   'files': {name: hashlib.sha256((retained / name).read_bytes()).hexdigest() for name in names}}
        for name in (*names, 'pre-swept-candidates.jsonl', 'search-leads.json'):
            if (retained / name).is_file() and not (retained / name).is_symlink():
                shutil.copyfile(retained / name, Path(workdir) / name)
        report['continuation'] = receipt
        Path(workdir, 'coverage-report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
        Path(workdir, 'coverage-continuation.json').write_text(json.dumps(receipt, indent=2), encoding='utf-8')
        print(json.dumps({'phase': 'COVERAGE_CONTINUATION', **receipt}), flush=True)
        return report
    run = os.environ.get("GITHUB_RUN_ID") or datetime.now(timezone.utc).strftime("manual-%Y%m%dT%H%M%SZ")
    retained = Path(state_root) / "search-coverage" / run
    document = json.loads(Path(__file__).with_name("bounty_queries.json").read_text(encoding="utf-8"))
    report = sweep(document, retained, Path(state_root) / "search-coverage", per_lane=per_lane, budget=budget)
    for name in (
        "coverage-plan.json", "coverage-report.json", "coverage-candidates.jsonl",
        "coverage-index.jsonl", "pre-swept-candidates.jsonl", "search-leads.json"
    ):
        if (retained / name).exists():
            shutil.copyfile(retained / name, Path(workdir) / name)
    return report


if __name__ == "__main__":
    raise SystemExit(main())
