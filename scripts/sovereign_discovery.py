"""Stream source-bound agent decisions into durable, generation-fenced dispatch.

No issue classification lives here. The agent chooses; these gates check its evidence.
"""
from collections import Counter
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from actions_github import GitHub, GitHubError, StateStore, task_id, utcnow
from pipeline_evidence import digest, require_evidence


def discover(lanes, max_dispatches=2, live=False, state_dir=None, hydrate_only=False,
             finder=None, api=None, store=None, preparation_budget=None, hydrate_batch=None):
    from actions_dispatch import dispatch, repository_size_kb, repository_over_capacity
    from agent_door import find_issues
    folder = Path(state_dir or os.environ.get("BOUNTY_STATE_DIR", "scratch/actions-discovery"))
    folder.mkdir(parents=True, exist_ok=True)
    api, store = api or GitHub(), store or StateStore()
    counts, dispatched, seen = Counter(), [], set()
    refusal_counts, qualified_ids = Counter(), set()
    capacity = {}
    ledger = None
    # One workflow concurrency group serializes cache writers. Per-task remote CAS is
    # still authoritative for ownership, including callers outside this workflow.
    con = sqlite3.connect(folder / "agent-queue.sqlite3", timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS decisions(task_id TEXT PRIMARY KEY,payload TEXT,"
                "revision TEXT,disposition TEXT,at TEXT)")

    def records():
        nonlocal ledger
        if ledger is None:
            from work_contracts import enabled as work_contract_enabled
            ledger = list((store.records(strict=True) if work_contract_enabled() else store.records()) or ())
        return ledger

    def event(phase, **fields):
        document = {"at": utcnow(), "phase": phase, **fields}
        with (folder / "agent-events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(document) + "\n")
        print(json.dumps(document), flush=True)

    def save(identity, row, disposition):
        con.execute("INSERT OR REPLACE INTO decisions VALUES(?,?,?,?,?)",
                    (identity, json.dumps(row), digest(row), disposition, utcnow()))
        con.commit()

    def ingest(row):
        revision = digest(row)
        if revision in seen:
            return
        seen.add(revision)
        identity = task_id(row["repo"], row["issue"])
        save(identity, row, "received")
        counts["received"] += 1
        try:
            lane = row.get("source_lane") or row.get("lane")
            # 'bounty' was the old admission type, not a configurable search lane.
            if lane == "bounty":
                lane = "normal"
            if lane not in lanes:
                raise ValueError("OUT_OF_LANE")
            context = api.issue_context(row["repo"], row["issue"])
            proof, verdict = require_evidence(row, context)
            from bounty_admission import escrow_only_refusal
            escrow_refusal = escrow_only_refusal(proof.get("funding"))
            if escrow_refusal:
                # The escrow-only rule lived only in admit(), which this path never calls -
                # so a row could pass evidence, vitality and capacity here and be dispatched
                # with no platform attestation at all. Measured 2026-11-06: the hydration
                # workflow replays a durable queue whose oldest entry predates the
                # escrow-only door, and it set no escrow variable besides. Raising here is
                # how the other gates report: a named refusal in the census, the row held.
                raise ValueError(escrow_refusal)
            from commercial_context import revalidate as revalidate_commercial
            revalidate_commercial(api, context, proof)
            context["lane"] = row.get("lane")
            if row.get("repo", "").lower() == "expensify/app" or "expensify" in str(context.get("repo", "")).lower():
                raise ValueError("ADVERSARIAL_CLOSED_ASSIGNMENT_REPO")
            if repository_over_capacity(repository_size_kb(api, context["repo"])):
                raise ValueError("CAPACITY_EXCLUDED")
            from bounty_admission import repository_intent, competition as check_competition
            from actions_dispatch import merge_evidence
            repo_ev = merge_evidence(api, context["repo"], {})
            merge_ok, merge_reason = repository_intent(repo_ev)
            if not merge_ok:
                raise ValueError(merge_reason)
            # Law 86 & 88: Revalidate live PR competition before consuming delivery capacity
            live_competition = check_competition(api, context["repo"], context["issue_number"])
            if live_competition and live_competition.get("blocking"):
                raise ValueError(live_competition.get("reason", "COMPETING_OPEN_PRS"))
            verdict = live_competition or verdict
            counts["qualified"] += 1
            qualified_ids.add(identity)
            if not live:
                save(identity, row, "preview")
                return
            if len(dispatched) >= max_dispatches:
                save(identity, row, "capacity_wait")
                counts["capacity_wait"] += 1
                return
            if "used" not in capacity:
                active = []
                for status in ("queued", "in_progress", "waiting", "pending", "requested"):
                    active.extend(api.workflow_runs(store.repo, status=status))
                reservations = {r["task_id"] for r in records()
                                if r.get("status") in ("DISPATCHING", "DISPATCHED", "CLAIMED", "ENGINEERING", "VERIFIED", "PUBLISHING")}
                capacity["used"] = max(len({r["id"] for r in active}), len(reservations))
            concurrency_limit = max(max_dispatches, 4)
            if capacity["used"] >= concurrency_limit:
                save(identity, row, "capacity_wait")
                counts["capacity_wait"] += 1
                return
            options = {} if preparation_budget is None else {'preparation_budget': preparation_budget}
            from work_contracts import enabled as work_contract_enabled
            if work_contract_enabled():
                options['work_records'] = records()
            result = dispatch(api, store, context, proof, [lane],
                              sovereign_admission=True, competition=verdict, **options)
            dispatched.append(result)
            capacity["used"] += 1
            save(identity, row, "dispatched")
            event("DISPATCHED", task_id=identity)
        except (ValueError, GitHubError, OSError, KeyError, TypeError) as exc:
            reason = str(exc)
            counts[reason] += 1
            refusal_counts[reason] += 1
            # Terminal gate failures under mission policy (escrow, vitality, capacity)
            # must be marked 'refused' so the hydration drain does not loop on them.
            # CAPACITY_EXCLUDED is a permanent repository size rejection (>750MB/runner ceiling)
            # and must be marked 'refused' so over-capacity repos do not pin the queue forever.
            terminal = (
                reason in (
                    "NO_PLATFORM_ESCROW", "REPOSITORY_MERGES_STALE",
                    "REPOSITORY_INTENT_UNMERGED", "OUT_OF_LANE", "COMPETING_OPEN_PRS",
                    "COMPETITION_SWARM", "REPOSITORY_UNAVAILABLE", "Repository is unavailable",
                    "Bounded dispatch attempts exhausted", "ADVERSARIAL_CLOSED_ASSIGNMENT_REPO",
                    "CAPACITY_EXCLUDED", "COMMERCIAL_CONTEXT_UNAVAILABLE",
                )
                or reason.startswith("Admission source changed")
                or reason.startswith("Existing durable task state")
                or reason.startswith("Competition swarm")
                or reason.startswith("Linked open PR")
                or reason.startswith("Issue already resolved")
                or reason.startswith("Admitted issue is no longer open")
                or reason.startswith("Dispatch blocked:")
                or reason.startswith("Paid offer")
                or reason.startswith("Publication blocked:")
                or reason.startswith("COMMERCIAL_REVIEW_REQUIRED")
                or reason.startswith("COMMERCIAL_REVIEW_")
                or reason.startswith("CAPACITY_EXCLUDED")
                or reason.startswith("NO_PLATFORM_ESCROW")
                or reason.lower().startswith("repository is unavailable")
                or "not found" in reason.lower()
                or "no free service" in reason.lower()
                or "unpriced" in reason.lower()
            )
            disposition = "refused" if terminal else "deferred"
            save(identity, row, disposition)
            event("AGENT_HANDOFF_DEFERRED", task_id=identity, reason=reason, disposition=disposition)

    door = {}

    def write_summary():
        pending = con.execute("SELECT count(*) FROM decisions WHERE disposition IN "
                              "('capacity_wait','deferred','received')").fetchone()[0]
        summary = {"at": utcnow(), "mode": "LIVE" if live else "READ_ONLY",
                   "door_reason": door.get("reason"), "counts": dict(counts),
                   "qualified_unique": len(qualified_ids), "dispatched": dispatched,
                   "pending_hydration": pending}
        for name, document in (("receipts.jsonl", summary),
                               ("census.jsonl", {**summary, "refusals": dict(refusal_counts)})):
            with (folder / name).open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(document) + "\n")
        print(json.dumps(summary), flush=True)
        return summary
    try:
        if hydrate_only:
            # Drain only rows that are under active consideration, retiring stale rows
            query = "SELECT payload FROM decisions WHERE disposition IN ('capacity_wait','deferred') ORDER BY at"
            if hydrate_batch:
                query += f" LIMIT {int(hydrate_batch)}"
            rows = [json.loads(r[0]) for r in con.execute(query)]
            for row in rows:
                ingest(row)
            door = {"reason": "HYDRATE_ONLY"}
        else:
            agent_workspace_root = os.environ.get("BOUNTY_AGENT_WORKSPACE") or str(Path(tempfile.gettempdir()) / "bounty-agent-workspaces")
            door = (finder or find_issues)(root=agent_workspace_root,
                rounds=int(os.environ.get("BOUNTY_AGENT_ROUNDS", "2")),
                timeout=int(os.environ.get("BOUNTY_AGENT_TIMEOUT", "600")),
                limit=int(os.environ.get("BOUNTY_AGENT_ROW_LIMIT", "0")),
                on_admitted=ingest, lanes=lanes,
                task_history=records(),
                prior_refusals=[r for r in records() if str(r.get("status", "")).startswith("REJECTED_")])
            for row in door.get("rows") or []:
                ingest(row)
            for refusal in door.get("refused") or []:
                counts[refusal.get("reason", "UNKNOWN_REFUSAL")] += 1
                refusal_counts[refusal.get("reason", "UNKNOWN_REFUSAL")] += 1
            if len(dispatched) < max_dispatches:
                backlog_query = "SELECT payload FROM decisions WHERE disposition IN ('capacity_wait','deferred') ORDER BY at"
                if hydrate_batch:
                    backlog_query += f" LIMIT {int(hydrate_batch)}"
                backlog_rows = [json.loads(r[0]) for r in con.execute(backlog_query)]
                for row in backlog_rows:
                    if len(dispatched) >= max_dispatches:
                        break
                    ingest(row)
        return write_summary()
    except Exception as exc:
        counts["DISCOVERY_ERROR"] += 1
        event("DISCOVERY_ERROR", error=type(exc).__name__, reason=str(exc))
        write_summary()
        raise
    finally:
        con.close()
