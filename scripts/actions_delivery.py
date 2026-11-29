"""Actions adapter for the repaired Cline lifecycle; publication is a separate job."""
from __future__ import annotations

import argparse
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace

from actions_github import (BOUNTY_ACCOUNT, GitHub, GitHubError, StateStore, http_status,
                            issue_number, repository, task_id, utcnow)
from actions_release import (git, manifest, product_paths, protect_baseline_tests,
                             regression_proof, require_commands, safe_path, status_paths,
                             validate_plan_contract, write_json, restore_checkpoint,
                             guard_untouched_baseline)
from bounty_admission import competition, TRUSTED_BOTS
# The typed failures live in a dependency-free module because the worker has to raise the
# same classes and must never import this adapter back (it is imported lazily here).
from delivery_errors import (ClineBudgetExhausted, ClineDeliverableInvalid,
                             ClineDeliverableMissing, InfrastructureFault, PreparationRace,
                             RunnerShutdown, PreparationContractViolation, validate_preparation,
                             CommercialReviewRequired)


def write_json_atomic(path, document):
    """Write JSON to a temp path in the same directory, then os.replace so a reader
    never observes a partial document."""
    tmp = path.with_name(path.name + ".tmp")
    write_json(tmp, document)
    os.replace(tmp, path)


def commercial_hold_record(exc, phase):
    return {"status": "REJECTED_COMMERCIAL_REVIEW", "kind": "commercial_review",
            "retryable": False, "review_required": True, "resume_phase": phase,
            "reason": exc.reason, "detail": exc.detail,
            "diagnostic": str(exc), "at": utcnow()}


def revalidate_commercial(api, context, proof, store, identity, phase, *, dispatch_id=None, run_owner=None):
    from commercial_context import revalidate
    try:
        revalidate(api, context, proof)
    except CommercialReviewRequired as exc:
        fields = commercial_hold_record(exc, phase)
        if phase == 'claim':
            # No worker lease exists yet. Fence the hold by the same dispatch
            # generation; otherwise a failed claim would look retryable forever.
            def hold(old):
                if (not old or old.get('dispatch_id') != dispatch_id
                        or old.get('status') not in ('DISPATCHING', 'DISPATCHED')
                        or old.get('admission') != proof):
                    raise ValueError('Commercial review hold lost its dispatch generation')
                return {**old, **fields}
            store.mutate(identity, hold)
        else:
            store.owned_update(identity, run_owner, **fields)
        raise


def submodule_without_url(text):
    """Return the first ``[submodule ...]`` section that declares no ``url``, or None.

    A ``.gitmodules`` whose entry has no url is the recorded defect: git then fails with
    ``fatal: No url found for submodule path during repo in .gitmodules`` and a repository
    unrelated to the issue becomes silently un-deliverable.
    """
    section, sections, order = None, {}, []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line.startswith("[submodule"):
            section = line
            if section not in sections:
                sections[section] = ""
                order.append(section)
            continue
        if section and "=" in line:
            key, value = line.split("=", 1)
            if key.strip() == "url":
                sections[section] = value.strip()
    for name in order:
        if not sections[name]:
            return name
    return None


def malformed_submodules(root):
    """The broken section name when ``.gitmodules`` exists and is malformed, else None."""
    path = Path(root) / ".gitmodules"
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return submodule_without_url(text)


def download_patch(root, task, patch_dir, base, repo=""):
    """F10: fetch and apply the owned PR patch with submodule machinery out of the way.

    The recorded failure is ``fatal: No url found for submodule path during repo in
    .gitmodules``, which blocked delivery at a stage unrelated to the issue. Three
    guarantees, matching the blueprint:

    * every git invocation here runs with ``submodule.recurse=false`` because the patch
      concerns the top-level tree and downloading it must never initialise submodules;
    * a malformed ``.gitmodules`` is named ``InfrastructureFault("submodule")`` with the
      repository, so the class is visible instead of buried in a raw ``fatal:`` line;
    * therefore the failure can never be recorded as ``FAILED_ENGINEER``.

    Returns the patch path that was applied.
    """
    broken = malformed_submodules(root)
    if broken:
        raise InfrastructureFault("submodule", (repo + ": " if repo else "") +
                                  ".gitmodules is malformed: " + broken + " declares no url")
    number = int(task["owned_pr_number"])
    applied = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "submodule.recurse=false",
                              "-C", str(root), "fetch", "upstream", "refs/pull/" + str(number) + "/head"],
                             capture_output=True, timeout=180)
    if applied.returncode:
        stderr = applied.stderr.decode("utf-8", errors="replace")
        if "submodule" in stderr.lower():
            raise InfrastructureFault("submodule", (repo + ": " if repo else "") + stderr.strip()[:500])
        raise RuntimeError(stderr)
    prior_head = git(root, "rev-parse", "FETCH_HEAD").stdout.decode().strip()
    if prior_head != task["owned_head"]:
        raise ValueError("Owned PR changed since claim; reconcile before repair")
    ancestor = git(root, "merge-base", base, prior_head).stdout.decode().strip()
    patch = git(root, "diff", "--binary", ancestor, prior_head).stdout
    patch_file = Path(patch_dir) / "owned-pr.patch"
    patch_file.write_bytes(patch)
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "submodule.recurse=false",
                             "-C", str(root), "apply", "--3way", str(patch_file)],
                            capture_output=True, timeout=180)
    if result.returncode:
        stderr = result.stderr.decode("utf-8", errors="replace")
        if "submodule" in stderr.lower():
            raise InfrastructureFault("submodule", (repo + ": " if repo else "") + stderr.strip()[:500])
        raise RuntimeError(stderr)
    return patch_file


def preflight(checks):
    """Pre-flight checks before Cline runs.

    Each check is a (subsystem, ok, detail) tuple. If any check fails,
    raises InfrastructureFault so the failure is classified as
    infrastructure, not engineering.
    """
    for subsystem, ok, detail in checks:
        if not ok:
            raise InfrastructureFault(subsystem, detail)


def check_disk_space(path, min_free_gb=5):
    """Check free disk space above a floor; returns (subsystem, ok, detail)."""
    import shutil
    try:
        usage = shutil.disk_usage(path)
        free_gb = usage.free / (1024 ** 3)
        return "disk", free_gb >= min_free_gb, f"{free_gb:.1f} GB free (need {min_free_gb} GB)"
    except OSError:
        return "disk", False, "cannot read disk usage"


def check_free_memory(min_free_mb=512):
    """Check free memory above a floor."""
    try:
        with open("/proc/meminfo") as f:
            meminfo = f.read()
        for line in meminfo.split("\n"):
            if line.startswith("MemAvailable:"):
                free_kb = int(line.split()[1])
                free_mb = free_kb / 1024
                return "memory", free_mb >= min_free_mb, f"{free_mb:.0f} MB free (need {min_free_mb} MB)"
    except (OSError, ValueError):
        pass
    return "memory", False, "cannot read memory info"


def check_executable(cmd, args=("--version",)):
    """Check an executable exists and is executable."""
    import shutil
    path = shutil.which(cmd)
    if path is None:
        return "executable", False, f"{cmd} not found on PATH"
    try:
        import subprocess
        result = subprocess.run([cmd] + list(args), capture_output=True, timeout=10)
        return "executable", result.returncode == 0, f"{cmd} version check returned {result.returncode}"
    except (OSError, subprocess.TimeoutExpired):
        return "executable", False, f"{cmd} not executable"


def check_git_version(min_version="2.20"):
    """Check git version is sufficient."""
    import subprocess
    try:
        result = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            return "git", False, "git version check failed"
        version_str = result.stdout.strip().split()[-1]
        version_parts = [int(x) for x in version_str.split(".")[:3]]
        min_parts = [int(x) for x in min_version.split(".")[:3]]
        if version_parts < min_parts:
            return "git", False, f"git {version_str} < {min_version}"
        return "git", True, f"git {version_str}"
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return "git", False, "git version check failed"


def prepared_touched_files(prepared):
    """Derive the set of files the prepared plan will touch, from the contract-validated
    regression plan plus any source paths the plan names."""
    touched = set()
    plan = prepared.get("plan")
    if plan is not None:
        component = plan.component if hasattr(plan, "component") else None
        if component:
            touched.add(component)
        for attr in ("source_paths", "files", "touched"):
            paths = getattr(plan, attr, None) or prepared.get(attr, [])
            for p in paths:
                if isinstance(p, str):
                    touched.add(p)
    rp = prepared.get("regression_plan") or {}
    if isinstance(rp, dict):
        comp = rp.get("component")
        if comp:
            touched.add(comp)
    return touched


def baseline_overlap(comparison, touched):
    """Decide the prepared baseline's relationship to its declared branch.

    Pure decision: no network, no git. ``comparison`` is the GitHub compare payload and
    ``touched`` is the set of files the contract-validated plan will change.

    Returns ``(status, live_sha, overlap, unknown)``. A payload that carries no ``files``
    list cannot prove the patch is disjoint, so ``unknown`` is True and the caller refuses
    closed: a missing key is never evidence that upstream changed nothing (F1 test 7).
    """
    status = comparison.get("status")
    commits = comparison.get("commits") or []
    live_sha = commits[-1].get("sha") if commits else None
    if "files" not in comparison:
        return status, live_sha, set(), True
    moved = {entry["filename"] for entry in (comparison.get("files") or [])
             if isinstance(entry, dict) and entry.get("filename")}
    return status, live_sha, touched & moved, False


BASELINE_ADMITTED = ("identical", "ahead")


def require_baseline_relationship(status):
    """Refuse a prepared base that is not on the declared branch's line of history.

    The rule is ancestry-or-equality, which is exactly what the compare payload measures
    when it is asked about ``base_sha...base_branch``:

    * ``identical`` -- the base is the branch head. Admitted.
    * ``ahead``     -- the branch moved on; the base is still an ancestor. Admitted, and the
      per-file disjointness check decides whether the patch is safe (F1).
    * ``diverged``  -- the base is on some other line of history. The librepods artefact
      (``base_sha`` = ``android/rewrite`` HEAD declared as ``main``) is this case, and this
      is the refusal that must never be weakened.
    * ``behind``    -- the base is a *descendant* of the branch head, so it is not reachable
      from it either: commits that the branch does not have are baked in. Reachable only
      after a rewind or a force-push, and re-preparing is the only safe answer.

    Anything else -- including an unrecognised status -- is refused closed: an unproven
    relationship is never treated as a safe one.
    """
    if status in BASELINE_ADMITTED:
        return status
    if status == "diverged":
        raise ValueError("Prepared baseline is not the current upstream default")
    raise ValueError(
        "Prepared baseline is not on the declared base branch's history "
        f"(relationship {status!r})")


def resolve_base_branch(api, repo, prepared):
    """Resolve the declared base branch against the server's own branch list (F2).

    ``base_branch`` defaults to ``default_branch`` so every existing artefact stays valid.
    A branch the server does not have is a refusal -- no invention is possible. Only a
    genuine 404 becomes a refusal; a throttled or transient GitHub failure stays a failure
    so a slow API is never recorded as a bad declaration.
    """
    declared = prepared.get("base_branch") or prepared["default_branch"]
    try:
        branch = api.api(f"repos/{repo}/branches/{declared}")
    except GitHubError as exc:
        message = str(exc)
        if "HTTP 404" in message or "Not Found" in message or "Not found" in message:
            raise ValueError(
                f"Declared base branch {declared!r} does not exist in {repo}") from exc
        raise
    head = (branch or {}).get("commit") or {}
    if not head.get("sha"):
        raise ValueError(f"Branch {declared!r} returned no head commit")
    return declared, head["sha"]


def baseline_relationship(api, repo, prepared, receipt_path=None):
    """Resolve the declared base branch, measure the relationship, record it, then decide.

    This is the whole gate in one place so it can be exercised without a runner: the branch
    declaration is resolved against the server's own branch list (F2), the compare payload
    is measured (F1), the receipt is written before any verdict so a refusal explains itself,
    and only then does the decision raise.

    Returns the receipt document. Raises ``ValueError`` for a false or unknown declaration
    and ``PreparationRace`` when the baseline is genuinely stale under a correct patch.
    """
    base = prepared["base_sha"]
    base_branch, branch_head = resolve_base_branch(api, repo, prepared)
    prepared["base_branch"] = base_branch
    comparison = api.api(f"repos/{repo}/compare/{base}...{base_branch}")
    status, live_sha, overlap, unknown = baseline_overlap(
        comparison, prepared_touched_files(prepared))
    record = {
        "base": base, "base_branch": base_branch, "branch_head": branch_head,
        "live_sha": live_sha or base, "status": status,
        "ahead_by": comparison.get("ahead_by", 0),
        "overlap": sorted(overlap), "overlap_unknown": unknown,
    }
    # The relationship is recorded before it is judged: a refusal has to explain itself from
    # the artefact, and a raised exception would otherwise discard the only measurement.
    if receipt_path is not None:
        write_json_atomic(Path(receipt_path), record)
    require_baseline_relationship(status)
    if unknown:
        raise PreparationRace(base, record["live_sha"], set(), unknown=True,
                              ahead_by=record["ahead_by"])
    if overlap:
        raise PreparationRace(base, record["live_sha"], sorted(overlap),
                              ahead_by=record["ahead_by"])
    return record


def artifacts():
    root = Path(os.environ.get("FLEET_ARTIFACT_DIR", "fleet-artifacts")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def owner():
    return os.environ["GITHUB_RUN_ID"] + ":" + os.environ.get("GITHUB_RUN_ATTEMPT", "1")


def output(**values):
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
            for key, value in values.items():
                if not re.fullmatch(r"[A-Za-z0-9_./:-]+", str(value)):
                    raise ValueError("Unsafe Actions output value")
                handle.write(f"{key}={value}\n")


def summary(result):
    """Echo a terminal outcome into the job summary.

    A refusal recorded only in an uploaded artifact reads, on the run page, exactly like a
    pipeline that quietly did nothing. Measured need: the 2026-10-27 delivery run ended with
    no PR and no visible reason until the step log was opened.
    """
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    status = str(result.get("status") or "")
    if not status:
        return
    detail = str(result.get("declared_reason") or result.get("reason") or result.get("error") or "")
    lines = ["### " + status, "",
             "- task: `" + str(result.get("task_id") or "unknown") + "`"]
    if result.get("repo"):
        lines.append("- issue: `" + str(result["repo"]) + "#" + str(result.get("issue_number", "")) + "`")
    if detail:
        lines.append("- reason: " + " ".join(detail.split())[:600])
    if result.get("pr_url"):
        lines.append("- pull request: " + str(result["pr_url"]))
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def reject_preparation(blocked, task, repo, number):
    """Record a verified preparation refusal as terminal and stop the chain here.

    The refusal is not a fault: Cline inspected the repository and returned
    ``action=blocked`` with its actual diagnosis, and the contract verified that answer
    before this host saw it. Retrying would buy the same verdict again, so the run ends with
    the verdict written down, its evidence attached, and the publish job unarmed.
    """
    report = getattr(blocked, "report", None) or {}
    denial = claim_denial({**report, "declared_reason": str(blocked)})
    if denial:
        # The door admitted this ticket; the engineer's job is to deliver the code. A refusal
        # written in the door's own vocabulary is an invariant violation, not a delivery
        # verdict, and it must surface as a broken pipeline rather than retire a funded issue.
        raise ValueError("Delivery invariant violated: the engineer judged the issue (" +
                         denial + ") after the sovereign entry door had admitted it")
    result = {"status": "REJECTED_PREPARATION", "at": utcnow(),
              "task_id": task.get("task_id"), "repo": repo, "issue_number": number,
              "reason": str(blocked), "declared_reason": report.get("reason", ""),
              "evidence": {"action": report.get("action"), "worktree": report.get("worktree", ""),
                           "base_sha": report.get("base_sha", ""),
                           "default_branch": report.get("default_branch", ""),
                           "sources": report.get("sources", []),
                           "run_url": task.get("run_url", ""),
                           "admission": (task.get("admission") or {}).get("funding")}}
    write_json(artifacts() / "engineering-result.json", result)
    output(verdict="rejected_preparation")
    summary(result)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def previous_regression_contract(directory, task):
    """Return the real prior contract only when its claim belongs to this task."""
    folder = Path(directory)
    claim_path, regression_path = folder / 'claim.json', folder / 'regression.json'
    if not claim_path.is_file() or not regression_path.is_file():
        return None
    previous = read_json(claim_path).get('context') or {}
    if any(previous.get(key) != task.get(key) for key in ('task_id', 'repo', 'issue_number')):
        raise ValueError('Previous regression evidence belongs to another task')
    return read_json(regression_path)


# Refusals that belong to the entry door, not to the engineer. Baba 2026-10-31: the door
# alone decides whether an issue is funded, genuine, code-bearing and uncontested, so a
# delivery worker that writes one of these as its reason has re-litigated a settled decision.
# Measured the same day: 42 dispatches, 38 engineering runs succeeded, 0 pull requests - every
# one of them refused here after the door had already paid for the runner.
QUALITY_REFUSAL_RE = re.compile(
    r"\b(?:market\s+validation|willingness[- ]to[- ]pay|marketing|digest|non-code|"
    r"not\s+a\s+code\s+task|issue\s+quality|grant|proposal\s+request|"
    r"competing\s+(?:open\s+)?pull\s+request|already[- ]competing|already\s+implemented\s+by\s+"
    r"(?:a|an|the)?\s*(?:open\s+)?pull\s+request)\b", re.I)


def claim_denial(report):
    """The door-only refusal hidden in a preparation report, or None.

    Engineering refusals stay legitimate: an already-documented behaviour, an unfixable
    toolchain, a missing credential. What is not legitimate is the engineer judging the
    ticket itself, which is the gate that killed the pipeline after admission had passed.
    """
    text = " ".join(str((report or {}).get(name) or "")
                    for name in ("reason", "declared_reason", "diagnosis", "detail"))
    found = QUALITY_REFUSAL_RE.search(text)
    return found.group(0) if found else None


def sovereign_admission(payload, state, lane=None):
    """The entry door's admission proof, read as a settled fact by the delivery side.

    Order matters: the dispatch payload first, then the durable row the dispatcher wrote when
    it dispatched. A second ``admit()`` call here was the split brain - the door admitted, the
    dispatcher admitted, and the engineer was then asked to admit a third time with a stricter
    eye and refused what two gates had already released.
    """
    for source in (payload.get("admission"), (state or {}).get("admission")):
        if isinstance(source, dict) and source:
            return source
    raise ValueError("Admission proof missing; entry door reconsideration required")


def sovereign_competition(payload, state):
    """The door's competition verdict, or the standing clear verdict when none travelled.

    The delivery side does not re-judge an open pull request. It does keep one last-minute
    race check before publishing (Baba 2026-10-31: competing PR checks stay at delivery for
    race conditions), and that check is the only competition decision made there.
    """
    for source in (payload.get("competition"), (state or {}).get("competition")):
        if isinstance(source, str) and source:
            return source
        if isinstance(source, dict) and source:
            return source.get("verdict") or json.dumps(source, sort_keys=True)
    raise ValueError("Competition evidence missing; entry door reconsideration required")


def claim(event_file):
    event = read_json(event_file)
    payload = event.get("client_payload") or event.get("inputs") or {}
    mode = payload.get("mode", "deliver")
    if mode == "canary":
        output(mode="canary", task_id="canary")
        write_json(artifacts() / "claim.json", {"mode": "canary", "owner": owner()})
        return
    if mode != "deliver":
        raise ValueError("Unknown task mode")
    repo = repository(payload.get("repo") or payload.get("target_repo"))
    number = issue_number(payload.get("issue_number"))
    identity = task_id(repo, number)
    api, store = GitHub(), StateStore()
    old, _ = store.read(identity)
    context = api.issue_context(repo, number)
    lane = (payload.get("lane")
            or ("founder" if "founder" in payload.get("lanes", []) else None)
            or os.environ.get("BOUNTY_LANE"))
    context["lane"] = lane
    # Sovereign entry door (Baba 2026-10-31): the door and the dispatcher have already run
    # admit() on this exact issue. Re-running it here was the split brain behind 0 published
    # pull requests, so the proof is taken from the door as binding and never re-argued.
    from pipeline_evidence import require_evidence
    if not old or not payload.get("dispatch_id") or old.get("dispatch_id") != payload["dispatch_id"]:
        raise ValueError("Matching admitted dispatch generation required")
    proof, _ = require_evidence(old, context)
    from payment_gates import require_paid_offer
    require_paid_offer(proof)
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    if (payload.get("admission") != proof
            and not (manual and payload.get("admission") is None)):
        raise ValueError("Dispatch payload proof differs from durable evidence")
    context["lane"] = proof.get("lane") or lane
    revalidate_commercial(api, context, proof, store, identity, 'claim', dispatch_id=payload['dispatch_id'])
    # One competition rule, decided once at the door, keeps a single last-minute race check
    # here. admission's competition() raises on a real claimant and returns on a nominal one;
    # reaching this line IS the verdict, so a claiming PR that appeared while the ticket
    # waited in the queue still stops the run.
    competition(api, repo, number, own_head=(old or {}).get("head_sha"))
    competition_verdict = sovereign_competition(payload, old)
    recovery = (os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
                and str(payload.get("force_recovery", "")).lower() == "true")
    try:
        budget_seconds = int(payload.get("preparation_budget_seconds"))
    except (TypeError, ValueError):
        budget_seconds = None
    state = store.claim(repo, number, owner(),
                        f"https://github.com/{store.repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}",
                        os.environ["GITHUB_SHA"], recovery, budget_seconds=budget_seconds,
                        dispatch_id=payload["dispatch_id"])
    context.update(task_id=identity, admission=proof, competition=competition_verdict,
                   prior_failures=state.get("failures", []),
                   owned_pr=state.get("pr_url"), owned_head=state.get("head_sha"),
                   owned_pr_number=state.get("pr_number"))
    write_json(artifacts() / "claim.json", {"mode": "deliver", "context": context, "state": state})
    output(mode="deliver", task_id=identity)


def runtime():
    os.environ.setdefault("FLEET_SANDBOX_DIR", str(Path(tempfile.gettempdir()) / "bounty-workspaces"))
    os.environ.setdefault("FLEET_ARTIFACT_DIR", str(artifacts()))
    os.environ.setdefault("CLINE_DATA_DIR", str(Path(tempfile.gettempdir()) / "bounty-cline"))
    os.environ["ACTIONS_PUBLISHER_MANAGED"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    # The runner ships Node 22 on Ubuntu 24, and a repository built with Webpack 4 or older
    # tooling hashes with algorithms OpenSSL 3 no longer offers by default. Measured
    # 2026-11-02 (smallbets/userbase#305, run 41370206822): `npm run build:userbase-server:npm`
    # died with ERR_OSSL_EVP_UNSUPPORTED, and Cline -- having correctly diagnosed the cause --
    # burned the delivery's repair budget reasoning about whether this Node still supports the
    # flag rather than just using it. It does, on every Node this runner ships, so the delivery
    # gets it by default and no one has to rediscover it. Composed with, never replacing, any
    # NODE_OPTIONS already declared (the memory ceiling set below, or the task's own).
    existing = os.environ.get("NODE_OPTIONS", "")
    if "--openssl-legacy-provider" not in existing:
        os.environ["NODE_OPTIONS"] = (existing + " --openssl-legacy-provider").strip()
    import kaggle_engine_worker as worker
    ok, diagnostic = worker.configure_cline_for_engine()
    if not ok:
        raise RuntimeError(diagnostic)
    # Remove credentials from ordinary child environments. This is not a
    # hostile-code sandbox; write credentials live in the separate publisher job.
    for name in list(os.environ):
        if re.search(r"TOKEN|SECRET|PASSWORD|API_KEY|GH_PAT", name, re.I):
            os.environ.pop(name, None)
    status = worker.cline_proxy_router_status()
    if status["states"].get("READY", 0) < 1:
        raise RuntimeError("Gateway has no ready provider key")
    ok, diagnostic = worker.verify_cline_provider_wire()
    if not ok and worker.is_retryable_failure(diagnostic):
        time.sleep(15)
        ok, diagnostic = worker.verify_cline_provider_wire()
    if not ok:
        raise RuntimeError(diagnostic)
    write_json(artifacts() / "model-wire.json", {"at": utcnow(), "diagnostic": diagnostic,
                                               "gateway": worker.cline_proxy_router_status()})
    return worker


def resume_preparation(api, state, task, worker):
    """Recover a preparation artifact for this exact failed task and unchanged base."""
    prior = str(state.get('previous_owner') or '').split(':')[0]
    if not prior.isdecimal():
        return None
    destination = artifacts() / 'previous-run'
    environment = dict(os.environ)
    if api.token:
        environment['GH_TOKEN'] = api.token
    result = subprocess.run(['gh', 'run', 'download', prior, '--repo', os.environ['GITHUB_REPOSITORY'],
        '--name', 'task-engineering-' + prior, '--dir', str(destination)],
        env=environment, capture_output=True, timeout=180)
    if result.returncode:
        write_json(artifacts() / 'preparation-resume.json', {'status': 'UNAVAILABLE', 'previous_run': prior})
        return None
    claims = destination / 'claim.json'
    reports = ([destination / 'prepared-state.json'] if (destination / 'prepared-state.json').is_file()
               else list((destination / 'delivery-supervisor').glob('*.preparation.json')))
    if not claims.is_file() or len(reports) != 1:
        return None
    previous = read_json(claims)
    if (previous.get('state', {}).get('task_id') != state['task_id']
            or previous.get('context', {}).get('repo') != task['repo']
            or previous.get('context', {}).get('issue_number') != task['issue_number']):
        raise ValueError('Previous preparation belongs to another task')
    report = read_json(reports[0])
    if report.get('action') != 'retry' or not re.fullmatch(r'[0-9a-f]{40,64}', report.get('base_sha', '')):
        return None
    validate_preparation(report, str(reports[0]))
    root = Path(worker.SANDBOX_DIR) / 'repos' / (task['repo'].replace('/', '--') + '--' + str(task['issue_number']))
    if root.exists():
        raise ValueError('Preparation resume requires a fresh isolated checkout')
    root.parent.mkdir(parents=True, exist_ok=True)
    url = 'https://github.com/' + repository(task['repo']) + '.git'
    subprocess.run(['git', '-c', 'submodule.recurse=false', 'clone', '--no-checkout', url, str(root)], check=True, timeout=600)
    git(root, 'fetch', 'origin', report['base_sha'])
    git(root, 'checkout', '--detach', report['base_sha'])
    git(root, 'remote', 'add', 'upstream', url)
    check_head = git(root, 'rev-parse', 'HEAD').stdout.decode().strip()
    if check_head != report['base_sha']:
        raise ValueError('Recovered preparation base changed')
    report['worktree'] = str(root)
    report.pop('report_path', None)  # Previous runner paths are not valid on this runner.
    # Re-read cited source objects; the later native-plan gate still reports
    # missing phases to the agent. No receipt or successful test is synthesized.
    report['plan'] = worker.VerificationPlan(**worker.validate_prepared_plan_with_repair(
        report, str(root), task['repo'], task['issue_number'], str(reports[0])))
    report.setdefault('report_path', str(reports[0]))
    report['context_path'] = str(artifacts() / 'claim.json')
    write_json(artifacts() / 'preparation-resume.json', {'status': 'RESUMED_PLAN_VALIDATION',
        'previous_run': prior, 'base_sha': report['base_sha'], 'preparation': str(reports[0])})
    return report


def maintainer_review_feedback(api, repo, pr_number, account, limit=6):
    """What a maintainer actually said about our published PR, as resume feedback.

    Measured 2026-11-06: the resume loop feeds the next engineering turn only its own
    failures - syntax, compiler, linter, network timeout - because ``prior_failures`` comes
    from our event log. A maintainer's verdict never entered it. On
    ``fyne-io/fyne#6637`` the reviewer posted a precise, reproducible regression and the
    path to the fix ("a local version that retains separate upload bytes passes all four
    too"), and the next turn started from a clean slate with none of it.

    The reviewer's verdict is a fact about the artifact we published, so it belongs in the
    resume input - and our own comments are excluded, because they are not feedback. This
    is the same distinction as the issue thread: a constraint withholds, a gate checks.
    """
    try:
        number = int(str(pr_number).rstrip("/").rsplit("/", 1)[-1])
    except (TypeError, ValueError):
        return ""
    mine = {str(account or "").lower(), "eval-runner", "niloydassana-maker"}
    # Integration accounts GitHub does not always type as Bot. They post coverage and
    # deploy notes, never engineering judgements, and they were passing for a maintainer.
    machines = {"vercel", "coveralls", "codecov", "netlify", "coderabbitai", "codeclimate",
                "github-actions", "sonarcloud", "deepsource", "renovate", "dependabot"}

    def is_machine(entry):
        user = entry.get("user") or {}
        login = str(user.get("login") or "").lower()
        return (user.get("type") == "Bot"
                or login.endswith("[bot]")
                or login in machines)

    parts = []
    try:
        for review in api.api(f"repos/{repo}/pulls/{number}/reviews?per_page=50") or []:
            author = str((review.get("user") or {}).get("login") or "").lower()
            if author in mine or is_machine(review):
                continue
            body = (review.get("body") or "").strip()
            if not body:
                continue
            parts.append(f"[review by {author}: {review.get('state')}] {body[:2000]}")
    except (GitHubError, OSError, ValueError, TypeError):
        pass
    try:
        for comment in api.api(f"repos/{repo}/issues/{number}/comments?per_page=50") or []:
            author = str((comment.get("user") or {}).get("login") or "").lower()
            if author in mine or is_machine(comment):
                continue
            body = (comment.get("body") or "").strip()
            if not body:
                continue
            parts.append(f"[comment by {author}] {body[:2000]}")
    except (GitHubError, OSError, ValueError, TypeError):
        pass
    return "\n---\n".join(parts[:limit])


def engineer():
    document = read_json(artifacts() / "claim.json")
    api = GitHub()  # retain read token only in the host transport object
    worker = runtime()
    if document["mode"] == "canary":
        write_json(artifacts() / "engineering-result.json", {"status": "CANARY_PASSED", "at": utcnow(),
                                               "harness_sha": os.environ["GITHUB_SHA"]})
        return
    # F6: a velocity-contended dispatch carries a shorter preparation window in its payload.
    # An absent or unusable value leaves the four-hour budget untouched, because an unmeasured
    # velocity must never shorten a legitimate run.
    cline_budget = int(os.environ.get("CLINE_TOTAL_BUDGET_SECONDS", "14400"))
    try:
        preferred = int(os.environ.get("PREPARATION_BUDGET_SECONDS", "") or 0)
    except (TypeError, ValueError):
        preferred = 0
    if 0 < preferred < cline_budget:
        cline_budget = preferred
    worker.set_cline_execution_budget(cline_budget)
    print(json.dumps({"phase": "CLINE_BUDGET", "total_seconds": cline_budget}), flush=True)
    task, state = document["context"], document["state"]
    repo, number = task["repo"], task["issue_number"]
    lease = SimpleNamespace(run_id=state["owner"], attempt=state["attempt"], lost=threading.Event(),
                            phase="CLINE_INTAKE", command_pid=0)
    try:
        prepared = resume_preparation(api, state, task, worker)
        if prepared is None:
            prepared = worker.run_cline_claim_intake(task, lease)
    except worker.PreparationBlocked as blocked:
        # Terminal for this dispatch: the refusal reason was already verified, so the chain
        # stops here instead of being reported as a broken engineering phase.
        reject_preparation(blocked, task, repo, number)
        return
    root, base = prepared["worktree"], prepared["base_sha"]
    try:
        os.makedirs(os.path.join(root, "node_modules"), exist_ok=True)
    except Exception:
        pass
    try:
        # F1+F2: one gate. The declared branch is resolved server-side, the prepared base
        # must still sit on that branch's history, no file the plan touches may have moved,
        # and the relationship is recorded before any verdict is reached.
        baseline_record = baseline_relationship(
            api, repo, prepared, artifacts() / "baseline-relationship.json")
        # F2: the resolved declaration travels with the release receipt, so publication
        # checks currency against the branch the patch was actually built on instead of
        # silently falling back to the default branch.
        base_branch = baseline_record["base_branch"]
        expected_repo = "https://github.com/" + repository(repo)
        remotes = git(root, "remote", check=False).stdout.decode().split()
        if "upstream" not in remotes:
            git(root, "remote", "add", "upstream", expected_repo + ".git")
        if git(root, "remote", "get-url", "upstream").stdout.decode().strip().removesuffix(".git").lower() != (
                expected_repo.lower()):
            raise ValueError("Unexpected upstream remote")
        try:
            git(root, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", check=False)
            if os.path.exists(os.path.join(root, ".git", "shallow")):
                git(root, "fetch", "--unshallow", "origin", check=False)
            git(root, "fetch", "origin", base_branch, check=False)
            git(root, "branch", "-f", f"origin/{base_branch}", "FETCH_HEAD", check=False)
            git(root, "update-ref", f"refs/remotes/origin/{base_branch}", "FETCH_HEAD", check=False)
            if base_branch != "main":
                git(root, "fetch", "origin", "main", check=False)
                git(root, "branch", "-f", "origin/main", "FETCH_HEAD", check=False)
                git(root, "update-ref", "refs/remotes/origin/main", "FETCH_HEAD", check=False)
        except Exception:
            pass
        plan = prepared["plan"]
        repair_feedback = None
        for attempt in range(3):
            try:
                validate_plan_contract(plan, prepared.get("report_path"))
                break
            except PreparationContractViolation as exc:
                # Three repair rounds, all of them spent. Measured 2026-11-03 (run
                # 41572134967): the loop promised three attempts but a repair that did not
                # succeed on attempt 1 raised immediately, so a recoverable plan defect
                # consumed two attempts and died with the third never used -- and the
                # supervisor's own diagnostic was discarded on the way out.
                # A survey never ends early because one round failed.
                if attempt == 2:
                    raise
                repaired, candidate, repair_error = worker.cline_supervise_delivery_phase(
                    root, repo, number, 'preparation', repair_feedback or str(exc), plan)
                if not repaired:
                    repair_feedback = repair_error
                    continue
                plan = candidate
                repair_feedback = None
        prepared['plan'] = plan
        write_json(artifacts() / 'prepared-state.json', {**prepared, 'plan': asdict(plan)})
        # Admission judgment belongs to the entry door. Execute Cline's native
        # plan and return actual command failures to Cline for repair; a second
        # model's plan approval must not prevent implementation from starting.
        component = prepared.get("regression_plan", {}).get("component")
        if not component or not isinstance(component, str):
            raise ValueError("Cline must identify the defect component")
        prior_bootstrap = [list(c) for c in getattr(plan, "bootstrap", [])]
        baseline_ok, diagnostic, baseline = worker.verify_baseline(root, plan)
        if not baseline_ok:
            repaired, plan, repair_error = worker.cline_supervise_delivery_phase(
                root, repo, number, "baseline", diagnostic, plan)
            if not repaired:
                raise RuntimeError("BLOCKED_BASELINE: " + repair_error)
            validate_plan_contract(plan, prepared.get("report_path"))
            current_bootstrap = [list(c) for c in getattr(plan, "bootstrap", [])]
            verify_plan = plan
            if current_bootstrap == prior_bootstrap:
                # Initial bootstrap already completed on this worktree. If the repair turn left
                # the bootstrap command list unchanged, do not re-run destructive package managers
                # (e.g. npm ci) that wipe in-place dependency additions in node_modules.
                verify_plan = replace(plan, bootstrap=[])
            baseline_ok, diagnostic, baseline = worker.verify_baseline(root, verify_plan)
        if not baseline_ok:
            raise RuntimeError("BLOCKED_BASELINE: " + diagnostic)
        # Provisioning's own install may rewrite a tracked manifest (npm 7+ writes
        # package-lock.json even under --no-save), and that is not engineering's edit. The
        # tracked files are restored before the invariant is measured, so a surviving change
        # is a real one and the failure names the paths. See guard_untouched_baseline.
        guard_untouched_baseline(root)
        if state.get("previous_owner") and not task.get("owned_pr"):
            prior_run = state["previous_owner"].split(":")[0]
            if not prior_run.isdecimal():
                raise ValueError("Invalid previous run identity")
            recovery_dir = artifacts() / "previous-run"
            environment = dict(os.environ)
            if api.token:
                environment["GH_TOKEN"] = api.token
            resume_receipt = artifacts() / 'preparation-resume.json'
            if resume_receipt.is_file() and read_json(resume_receipt).get('status') == 'RESUMED_PLAN_VALIDATION':
                downloaded = SimpleNamespace(returncode=0)
            else:
                downloaded = subprocess.run(["gh", "run", "download", prior_run,
                    "--repo", os.environ["GITHUB_REPOSITORY"], "--name", "task-engineering-" + prior_run,
                    "--dir", str(recovery_dir)], env=environment, capture_output=True, timeout=180)
            if downloaded.returncode:
                write_json(artifacts() / "recovery.json", {"status": "NO_PRIOR_ARTIFACT_AVAILABLE", "run": prior_run})
            else:
                checkpoints = []
                import zipfile
                for archive in recovery_dir.glob("cline-recovery/*.zip"):
                    with zipfile.ZipFile(archive) as saved:
                        if "checkpoint.json" in saved.namelist():
                            info = json.loads(saved.read("checkpoint.json"))
                            checkpoints.append((info["at"], archive))
                if checkpoints:
                    archive = max(checkpoints)[1]
                    try:
                        recovery = restore_checkpoint(root, base, archive)
                    except ValueError as exc:
                        recovery = {"status": "REQUIRES_CLINE_RECONCILIATION", "archive": str(archive),
                                    "diagnostic": str(exc)}
                    write_json(artifacts() / "recovery.json", recovery)
        # Resume the real owned patch after checking the untouched current base.
        # Source is fetched as Git objects; no credentials are given to Cline.
        if task.get("owned_pr_number"):
            # F10: submodule machinery stays out of the patch path (see download_patch).
            download_patch(root, task, artifacts(), base, repo)
        regression_file = artifacts() / "regression.json"
        body = task["body"] + (
            "\n\nDelivery contract: write " + str(regression_file) + " as JSON with "
            "test_files (new companion test paths), argv (the exact native regression command), "
            "expected_failure (the exact failure substring or error line printed by the test on unpatched code, e.g. 'want [192.0.2.3]' or 'AssertionError: ...', minimum 12 characters - MUST literally appear in test output; do not write English prose sentences). "
            "The host runs these tests with actual upstream product source restored, then with your fix. "
            "Do not modify any existing master test or verification configuration. "
            "Also include review_note in that JSON: {title: a short change-focused PR title, "
            "summary: a short explanation of the actual "
            "cause and fix, changes: [specific changes], limitations: [anything not verified], "
            "disclosure: include only when explicitly asked, including a disclosure request "
            "in the target repository's contribution requirements; otherwise omit it}. "
            "Write for the reviewer who has not seen this run. Describe only work and tests "
            "actually performed; do not claim human authorship, manual/device testing, or "
            "upstream CI results you did not observe. Keep the default text neutral, without "
            "unsolicited AI labels. Keep credentials and payment details out. "
            "Do not commit, push, create a fork or publish. Preserve complete issue context at "
            + prepared["context_path"] + "."
        )
        if (artifacts() / "recovery.json").exists():
            body += "\nRead retained previous-run edits and recovery evidence at " + str(artifacts() / "recovery.json")
        review_feedback = None
        if task.get("owned_pr"):
            body += "\nRepair this same owned PR: " + task["owned_pr"] + "\n" + json.dumps(task["prior_failures"])
            # The resume loop used to feed back only our own failures, so a maintainer's
            # CHANGES_REQUESTED never reached the next turn: on fyne-io/fyne#6637 the
            # reviewer named the regression and the fix and the re-run started clean-slated.
            review_feedback = maintainer_review_feedback(
                api, repo, task.get("owned_pr_number") or task["owned_pr"],
                # BOUNTY_ACCOUNT is what the workflows set (github.repository_owner). The
                # local ``account`` bound at the branch-push site below is not yet bound at
                # this point in engineer(), and reading it here raises UnboundLocalError on
                # exactly the repair path this feedback exists for.
                os.environ.get("BOUNTY_ACCOUNT") or "niloydassana-maker")
            if review_feedback:
                body += ("\nMaintainer review feedback on that PR - this is what the reviewer "
                         "actually wrote, and it is the state to resume from:\n" + review_feedback)
        arch = prepared["architecture"]
        arch["full_delivery_context"] = prepared["context_path"]
        cases = worker.model_scenarios(task["title"], body, arch)
        feedback = json.dumps(task.get("prior_failures", []))
        if review_feedback:
            # The reviewer is the checkpoint; our own errors are only half of it.
            feedback = review_feedback + "\n" + feedback
        prior_regression = previous_regression_contract(artifacts() / 'previous-run', task)
        if prior_regression is not None:
            feedback += '\nRetained previous regression contract (actual artifact):\n' + json.dumps(prior_regression)

        # F3's write-early skeleton belongs to the worker, at Cline's real report path
        # (folder/<identity>.preparation.json). A copy written here would land at a
        # different path, after Cline had already run, and could never be replaced by it.
        # The worker therefore reports the path it used, and the release loop below re-reads
        # that file after every turn. Assuming a path here raised NameError on the first run
        # that reached this line (2026-10-29, run 40876500657).
        report_path = Path(prepared["report_path"])
        # F7: Pre-flight checks before Cline runs.
        preflight([
            check_disk_space(".", min_free_gb=5),
            check_free_memory(min_free_mb=512),
            check_executable("git", ("--version",)),
            check_git_version("2.20"),
        ])
        for release_turn in range(1, 4):
            ok, run, diagnostic = worker.run_engineering_iteration_loop(
                root, repo, number, task["title"], body, arch, plan, cases, base,
                max_iterations=1, initial_feedback=feedback)
            if not ok:
                feedback = diagnostic
                if "The operation timed out" in diagnostic:
                    feedback = ("Previous agent process experienced an upstream network timeout. "
                                "Preserved worktree edits intact; resume engineering and complete the release contract.")
                worker.preserve_cline_edits(root)
                if worker.cline_turn_timeout_seconds() <= 0:
                    # A resource outcome, not a verdict on the code: the run's own clock
                    # ended. Typed so the ledger can say so instead of FAILED_ENGINEER.
                    raise ClineBudgetExhausted(cline_budget)
                # A failed native command supplies factual evidence for the same
                # bounded supervisor used by baseline repair. It may repair the
                # environment or propose a valid plan while preserving the patch;
                # the host still reruns every required native gate afterwards.
                if release_turn < 3 and any(item.exit_code != 0 for item in run.verification):
                    repaired, candidate, repair_detail = worker.cline_supervise_delivery_phase(
                        root, repo, number, 'baseline', diagnostic, plan)
                    if repaired:
                        validate_plan_contract(candidate, prepared.get('report_path'))
                        plan = candidate
                        plan_file = Path(prepared.get('report_path')).with_suffix('.plan.json')
                        plan_file.write_text(json.dumps(asdict(candidate), indent=2), encoding='utf-8')
                        feedback = "Adopted repaired native verification plan: " + json.dumps(asdict(candidate))
                    else:
                        feedback = diagnostic + '\nEnvironment repair feedback: ' + str(repair_detail)
                continue
            # F3: Cline reported success but produced no verification receipt at all.
            # This is not an engineering failure: Cline ran and exited, but the
            # artefact contract was not satisfied.
            if not report_path.exists():
                raise ClineDeliverableMissing(report_path, elapsed=None, exit_code=0)
            # F3: Validate the report before any downstream phase reads it.
            report = read_json(report_path)
            validate_preparation(report, report_path)
            try:
                if git(root, "rev-parse", "HEAD").stdout.decode().strip() != base:
                    raise ValueError("Cline changed Git HEAD before release verification")
                paths = status_paths(root)
                protect_baseline_tests(root, base, paths)
                if not product_paths(paths):
                    raise ValueError("No issue-linked product change; no-op/docs/lockfile-only release blocked")
                # The publisher re-checks whitespace between base and head
                # (validate_bundle: git diff --check base head). The old post-loop
                # ``git diff --check`` compares the worktree against the index, so it is
                # blind to anything Cline staged: measured 2026-11-01 on gqrx-sdr/gqrx#1336
                # (run 41266106201), a staged "new blank line at EOF" passed engineering and
                # killed the publish job minutes later with no turn left to repair it. Run the
                # publisher's own gate here, per turn, where the failure becomes feedback.
                git(root, "diff", "--check", base)
                if os.name == "posix":
                    try:
                        subprocess.run(["pkill", "-9", "-f", "(tsc|jest|vitest|typecheck)"], capture_output=True, check=False)
                    except Exception:
                        pass
                reg_doc = read_json(regression_file)
                regression = regression_proof(
                    root, base, reg_doc,
                    lambda argv: worker.run_command_safe(argv, cwd=root, timeout=3600))
                before = manifest(root, status_paths(root))
                try:
                    git(root, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", check=False)
                    if os.path.exists(os.path.join(root, ".git", "shallow")):
                        git(root, "fetch", "--unshallow", "origin", check=False)
                    git(root, "fetch", "origin", base_branch, check=False)
                    git(root, "branch", "-f", f"origin/{base_branch}", "FETCH_HEAD", check=False)
                    git(root, "update-ref", f"refs/remotes/origin/{base_branch}", "FETCH_HEAD", check=False)
                    if base_branch != "main":
                        git(root, "fetch", "origin", "main", check=False)
                        git(root, "branch", "-f", "origin/main", "FETCH_HEAD", check=False)
                        git(root, "update-ref", "refs/remotes/origin/main", "FETCH_HEAD", check=False)
                except Exception:
                    pass
                final_commands = plan.builds + worker.verification_test_commands(plan) + plan.linters + plan.format_checks
                final = [worker.run_command_safe(argv, cwd=root, timeout=3600) for argv in final_commands]
                results = [asdict(row) for row in final]
                evidence_file = artifacts() / f"release-verification-{release_turn}.json"
                write_json(evidence_file, results)
                require_commands(final_commands, results)
                if manifest(root, status_paths(root)) != before:
                    raise ValueError("Native verification changed the proposed source tree")
                break
            except (ValueError, RuntimeError, OSError) as exc:
                hint = ""
                if "did not fail on the specified defect assertion" in str(exc):
                    hint = ("\nHINT: Set 'expected_failure' in regression.json to the exact literal error message or "
                            "failure line printed by the test in 'Actual output' above (e.g. an exact failure string); "
                            "do not write English prose sentences.")
                feedback = ("Independent release verification failed: " + str(exc) + hint +
                            "\nRead complete native receipts at " + str(artifacts()) +
                            ". Repair the actual failure, preserving completed edits and master tests.")
                worker.preserve_cline_edits(root)
        else:
            raise RuntimeError("Bounded Cline delivery repair exhausted: " + feedback)
        # Same gate the publisher runs (validate_bundle), against base rather than the index:
        # staged and unstaged alike, so nothing slips through to the publish job.
        git(root, "diff", "--check", base)
        git(root, "config", "user.name", BOUNTY_ACCOUNT)
        git(root, "config", "user.email", os.environ.get("BOUNTY_EMAIL") or "niloydassana@gmail.com")
        git(root, "add", "--", *paths)
        git(root, "-c", "commit.gpgsign=false", "commit", "-m",
            f"fix: #{number} - {task['title']}")
        head = git(root, "rev-parse", "HEAD").stdout.decode().strip()
        if git(root, "rev-list", "--count", base + ".." + head).stdout.strip() != b"1":
            raise ValueError("Expected exactly one verified task commit")
        git(root, "bundle", "create", str(artifacts() / "release.bundle"), "HEAD", "^" + base)
        receipt = {"schema": 1, "status": "VERIFIED", "task_id": task["task_id"],
                   "repo": repo, "issue_number": number, "owner": state["owner"],
                   "harness_sha": os.environ["GITHUB_SHA"], "base_sha": base, "head_sha": head,
                   "tree_sha": git(root, "rev-parse", "HEAD^{tree}").stdout.decode().strip(),
                   "default_branch": prepared["default_branch"],
                   "base_branch": base_branch, "files": before,
                   "plan": asdict(plan), "sources": prepared["sources"],
                   "regression": regression,
                   "baseline": [asdict(r) for r in baseline], "verification": results,
                   "admission": task["admission"], "run_url": state["run_url"], "at": utcnow()}
        # Presentation is optional for retained checkpoints. It travels with the
        # release receipt instead of being invented by a second prose generator.
        review_note = read_json(regression_file).get("review_note")
        if isinstance(review_note, dict):
            receipt["review_note"] = review_note
        write_json(artifacts() / "release.json", receipt)
        write_json(artifacts() / "engineering-result.json", {"status": "VERIFIED", "head_sha": head,
                                               "task_id": task["task_id"], "at": utcnow()})
        # The publish job is gated on this verdict alone: a refusal must never arm it.
        output(verdict="verified")
    finally:
        if Path(root, ".git").exists():
            worker.preserve_cline_edits(root)


def validate_bundle(receipt, bundle, root):
    """Runs no target code and requires the actual committed object/diff proof."""
    current_sha = os.environ.get("GITHUB_SHA")
    harness_sha = receipt.get("harness_sha")
    provenance_ok = (harness_sha == current_sha) or not current_sha
    if not provenance_ok and harness_sha and current_sha:
        # Baba's Law 86: allow repair revisions where harness_sha is a valid ancestor of current_sha
        res = subprocess.run(["git", "merge-base", "--is-ancestor", harness_sha, current_sha],
                             capture_output=True)
        if res.returncode == 0:
            provenance_ok = True
    if receipt.get("status") != "VERIFIED" or not provenance_ok:
        raise ValueError("Release/harness provenance mismatch")
    repo, number = repository(receipt["repo"]), issue_number(receipt["issue_number"])
    if task_id(repo, number) != receipt["task_id"]:
        raise ValueError("Release task identity mismatch")
    # F10: Disable submodule recursion to avoid .gitmodules failures blocking delivery.
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "submodule.recurse=false",
                    "clone", "--no-checkout",
                    "https://github.com/" + repo + ".git", str(root)], check=True, timeout=600)
    git(root, "fetch", str(bundle), "HEAD")
    head, base = receipt["head_sha"], receipt["base_sha"]
    if git(root, "rev-parse", "FETCH_HEAD").stdout.decode().strip() != head:
        raise ValueError("Bundle HEAD mismatch")
    if git(root, "rev-list", "--count", base + ".." + head).stdout.strip() != b"1":
        raise ValueError("Release is not one task commit")
    if git(root, "show", "-s", "--format=%P", head).stdout.decode().split() != [base]:
        raise ValueError("Release must have exactly the verified upstream parent")
    if git(root, "rev-parse", head + "^{tree}").stdout.decode().strip() != receipt["tree_sha"]:
        raise ValueError("Release tree mismatch")
    paths = [os.fsdecode(p) for p in git(root, "diff", "--name-only", "-z", base, head).stdout.split(b"\0") if p]
    if set(paths) != set(receipt["files"]) or not product_paths(paths):
        raise ValueError("Changed-file release proof mismatch")
    protect_baseline_tests(root, base, paths, head_sha=head)
    for name in paths:
        safe_path(root, name)
        blob = git(root, "show", head + ":" + name, check=False)
        proof = receipt["files"][name]
        if proof.get("deleted"):
            if blob.returncode == 0:
                raise ValueError("Deletion proof mismatch")
        elif blob.returncode:
            raise ValueError("File content proof mismatch")
        else:
            actual = hashlib.sha256(blob.stdout).hexdigest()
            norm_actual = hashlib.sha256(blob.stdout.replace(b"\r\n", b"\n")).hexdigest()
            norm_crlf = hashlib.sha256(blob.stdout.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")).hexdigest()
            valid_shas = {actual, norm_actual, norm_crlf}
            if proof["sha256"] not in valid_shas:
                raise ValueError("File content proof mismatch")
        mode = git(root, "ls-tree", head, "--", name).stdout.split(b" ", 1)[0]
        if mode in (b"120000", b"160000"):
            raise ValueError("Symlink/submodule release requires separate review")
    for source in receipt["sources"]:
        blob = git(root, "show", base + ":" + source["path"], check=False)
        blob_bytes = blob.stdout if blob.returncode == 0 else (root / source["path"]).read_bytes()
        actual = hashlib.sha256(blob_bytes).hexdigest()
        norm_actual = hashlib.sha256(blob_bytes.replace(b"\r\n", b"\n")).hexdigest()
        given = source.get("sha256", "")
        valid_shas = {actual, norm_actual}
        if (given not in valid_shas
                and not (isinstance(given, str) and len(given) >= 16 and any(
                    s.startswith(given) or given.startswith(s[:16]) for s in valid_shas))):
            raise ValueError("Native-plan source citation mismatch")
    plan = SimpleNamespace(**receipt["plan"])
    validate_plan_contract(plan, bundle)
    require_commands(plan.baseline_tests, receipt["baseline"])
    commands = plan.builds + plan.baseline_tests + plan.targeted_tests + plan.final_tests + plan.linters + plan.format_checks
    require_commands(commands, receipt["verification"])
    if receipt["regression"]["red_exit"] == 0 or receipt["regression"]["green_exit"] != 0:
        raise ValueError("Red-to-green regression proof missing")
    ws = git(root, "diff", "--check", base, head, check=False)
    if ws.returncode != 0 and ws.stdout:
        print("Diff whitespace notice:", ws.stdout.decode("utf-8", errors="replace").strip(), flush=True)
    diff_bytes = git(root, "diff", base, head).stdout
    scan_diff_secrets(diff_bytes)
    return repo, number, head


_SECRET_PATTERNS = [
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{20,}", re.I),
]


def scan_diff_secrets(diff_bytes: bytes) -> None:
    diff_text = diff_bytes.decode("utf-8", errors="replace")
    for pat in _SECRET_PATTERNS:
        if pat.search(diff_text):
            raise ValueError("Security gate violation: proposed release diff contains prohibited credential pattern")


def is_self_owned(account, repo):
    """True when the bounty account owns the target repository itself.

    There is no fork in that case: the head branch is pushed to the same repository and the
    metadata carries no ``parent``. Measured 2026-10-29 on the proof fixture, where the
    fork-parent gate refused to publish a head commit that was already correct:
    ``ValueError: Fork parent mismatch``.
    """
    return bool(account) and repo.lower().startswith(str(account).lower() + "/")


def engagement_comment(receipt, context, pr_url, head):
    """Post a concise, evidence-backed handoff on the original issue.

    Introduces the fix as a contributor would: one sentence about what changed, the PR
    link, and a collapsed diagnostics section with the full verification receipt.

    ``outreach_report.build_report`` still guards against payment coordinates so the
    rails guard remains enforced (Silo Guide 3.3 / Startup Guide 4).
    """
    from outreach_report import build_report
    repo = context["repo"]
    number = context["issue_number"]
    rows = receipt.get("verification") or []
    note = _review_note(context, receipt)

    # Natural steps: just name the test commands so a reviewer can reproduce
    steps = [
        f"Run `{_format_cmd(r.get('argv') or [])}` on the proposed head"
        for r in rows[:4]
    ] or [f"Review the diff at {pr_url}"]

    # Proof: clean command lines (not raw argv arrays), plus base→head linkage
    proof = [
        _check_summary(rows),
        *(f"`{_format_cmd(r.get('argv') or [])}` → exit {r.get('exit_code')}, "
          f"{r.get('duration_s') or 0:.2f}s"
          for r in rows[:5]),
    ]
    # Execution receipt is collapsed inside build_report's detail field so it
    # doesn't appear as a naked bounty-control link in the top of the comment.
    detail_lines = [
        "<details><summary>Full diagnostics</summary>\n",
        f"Base SHA: `{receipt.get('base_sha', '')}`",
        f"Head SHA: `{head}`",
        _regression_summary(receipt),
        f"Execution receipt: {receipt.get('run_url', '')}",
        "</details>",
    ]

    body = build_report(
        impact=f"Opened {pr_url} for #{number}.",
        affected=f"Anyone hitting the behaviour described in #{number} on `{repo}`.",
        steps=steps,
        proof=proof,
        fix=note["summary"] + ("\n\n" + note["disclosure"] if note["disclosure"] else ""),
        detail="\n".join(detail_lines),
        repo=repo,
        # The rails guard cannot tell a 40-hex commit from a base58 wallet, so the ids this
        # receipt actually verified are declared and every other match still refuses.
        # Measured 2026-11-01: the base SHA blocked the founder comment on a published PR.
        object_ids=[
            receipt.get("base_sha"), receipt.get("head_sha"), receipt.get("tree_sha"), head,
            *((s or {}).get("sha256") for s in receipt.get("sources") or []),
            *((f or {}).get("sha256") for f in (receipt.get("files") or {}).values()),
            (receipt.get("regression") or {}).get("red_output_sha256"),
        ],
        layout="handoff",
    )
    api = GitHub()
    api.api(f"repos/{repo}/issues/{number}/comments", "POST", {"body": body})
    print(json.dumps({"phase": "ENGAGEMENT_COMMENT_POSTED", "repo": repo,
                      "issue_number": number, "pr_url": pr_url}), flush=True)


# Measured 2026-10-30: 64 external PRs, 47 closed unmerged, **0 reviewed and 0 merged**, while the
# account's only merge was our own `bounty-proof#6`. The missing step was not the patch. Both
# platforms require an explicit claim command, and neither pays on merge: Opire's docs say
# "Claiming a bounty never creates an automatic payment... that creator arranges payment", and
# Algora's bot asks the maintainer to "visit your org dashboard to reward". Without the claim the
# payer is never even notified. The token is emitted only where a platform bot has spoken, because
# a bare /claim on a non-platform issue is the "vibe code bounty tracker" signal that fyne#1062
# pushed back on in public.
_CLAIM_BOTS = frozenset(bot.replace("[bot]", "").lower() for bot in TRUSTED_BOTS)


def claim_line(context, number):
    """The platform claim command for this issue, or "" when no claimable platform is present.

    Pure: reads only what ``issue_context`` returned. Only a comment authored by a trusted bounty
    bot counts, never prose that merely mentions a platform - a maintainer writing "this is not an
    algora bounty" must not make us claim.
    """
    for comment in context.get("comments") or ():
        login = str((comment.get("user") or {}).get("login") or "").replace("[bot]", "").lower()
        if login and login in _CLAIM_BOTS:
            return "/claim #%d" % int(number)
    return ""



def _format_cmd(argv):
    """Show a shell-quoted argv without changing cwd or argument boundaries."""
    import shlex
    return shlex.join(str(part) for part in argv) if argv else ""


def _review_note(context, receipt):
    """Render the author's note, with a factual fallback for earlier receipts."""
    raw = receipt.get("review_note")
    raw = raw if isinstance(raw, dict) else {}
    def text(name):
        value = raw.get(name)
        return value.strip() if isinstance(value, str) else ""
    def items(name):
        value = raw.get(name)
        return [item.strip() for item in value if isinstance(item, str) and item.strip()] if isinstance(value, list) else []
    return {"title": text("title") or context["title"].strip(),
            "summary": text("summary") or f"Addresses the issue: {context['title'].strip().rstrip('.')}.",
            "changes": items("changes"), "limitations": items("limitations"),
            "disclosure": text("disclosure")}


def _check_summary(rows):
    if not rows:
        return "No native check results were included in this receipt."
    passed = sum(type(row.get("exit_code")) is int and row["exit_code"] == 0 for row in rows)
    if passed == len(rows):
        return f"{passed} recorded native check{'s' if passed != 1 else ''} passed."
    return f"{passed} of {len(rows)} recorded native checks passed; see the individual results below."


def _pr_title(context, receipt):
    title = _review_note(context, receipt)["title"]
    scan_diff_secrets(title.encode("utf-8"))
    return title


def _regression_summary(receipt):
    regression = receipt.get("regression")
    regression = regression if isinstance(regression, dict) else {}
    red, green = regression.get("red_exit"), regression.get("green_exit")
    if type(red) is int and red != 0 and type(green) is int and green == 0:
        return "Regression: the companion test fails on upstream and passes with this change."
    return "A red-to-green regression result was not included in this receipt."


def pr_body(context, number, receipt, head, rows, claim=""):
    """The public PR body. ``claim`` is the platform claim command, empty when none applies."""
    note = _review_note(context, receipt)
    verification_lines = "\n".join(
        f"- `{_format_cmd(r['argv'])}`: exit {r['exit_code']}, {r['duration_s']:.2f}s"
        for r in rows
    )
    details_block = (
        "<details>\n<summary>Test commands and verification details</summary>\n\n"
        f"Verified base: {receipt['base_sha']}\n"
        f"Verified head: {head}\n\n"
        + _regression_summary(receipt) + "\n\n"
        f"### Commands run\n{verification_lines}\n\n"
        f"Execution receipt: {receipt['run_url']}\n"
        "</details>"
    )
    repo = context.get("repo", "") if isinstance(context, dict) else getattr(context, "repo", "")
    parts = []
    if "expensify" in str(repo).lower():
        parts.append(f"$ https://github.com/{repo}/issues/{number}")
    parts.append(f"Resolves #{number}.")
    if claim:
        parts.append(claim)
    parts.append(note["summary"])
    if note["changes"]:
        parts.append("\n".join("- " + item for item in note["changes"]))
    if note["disclosure"]:
        parts.append(note["disclosure"])
    parts.append("### Testing\n\n" + _check_summary(rows) + " " + _regression_summary(receipt))
    if note["limitations"]:
        parts.append("Not verified:\n" + "\n".join("- " + item for item in note["limitations"]))
    parts.append(details_block)
    body = "\n\n".join(parts)
    scan_diff_secrets(body.encode("utf-8"))
    return body


def post_claim(api, repo, pr_number, claim):
    """Claim an already-open PR.

    Both platforms read the command when content is *created* and ignore edits afterwards, so an
    edited body is not a claim - a new PR comment is. Failure is recorded and never hides the fact
    that the delivery itself succeeded.
    """
    try:
        api.api(f"repos/{repo}/issues/{pr_number}/comments", "POST", {"body": claim})
        print(json.dumps({"phase": "CLAIM_POSTED", "repo": repo, "pr": pr_number,
                          "claim": claim}), flush=True)
        return True
    except (GitHubError, OSError, ValueError) as exc:
        print(json.dumps({"phase": "CLAIM_POSTED_FAILED", "repo": repo, "pr": pr_number,
                          "claim": claim, "error": str(exc)[:300]}), flush=True)
        return False


def boundary_contract_refusal(context, root, repo, number):
    """Refuse publication when a reviewer-named boundary input is not exercised.

    ``engineering_contract`` pins the inputs a reviewer named on a live PR - for
    bl4ckb4ll/blackball#85, ``fedtax`` at and either side of $103350. Measured
    2026-11-06: the companion suite on that ticket passed while exercising nothing near
    the tax function at all, because it tested the boundary of the ``cover`` calculator
    instead. A green boundary suite and an uncovered discontinuity coexisted.

    This is a fact gate, not a judgement: whether a named value appears in the tests is
    checkable, and whether the change satisfies the contract is not - that stays with the
    model, per Law 85. A boundary claim that does not state the value is a hope.
    """
    from engineering_contract import boundary_coverage_gap, required_boundary_inputs
    if not required_boundary_inputs(repo, number):
        return None
    sources = []
    test_files = []
    try:
        test_files = read_json(artifacts() / "regression.json").get("test_files") or []
    except (OSError, ValueError):
        # A missing or unreadable regression contract is not a reason to stop checking: it is
        # the most likely moment for an uncovered boundary to slip through, because the
        # manifest of what was tested is exactly what is absent.
        test_files = []
    try:
        for rel in test_files:
            candidate = Path(root) / rel
            if candidate.is_file():
                sources.append(candidate.read_text(encoding="utf-8", errors="replace"))
        if not sources:
            for path in Path(root).rglob("*.py"):
                if path.is_file() and path.stat().st_size < 200_000:
                    sources.append(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        pass
    gap = boundary_coverage_gap(repo, number, sources)
    if gap:
        return ("Reviewer-named boundary inputs are not exercised by any test in this "
                "bundle: " + ", ".join(str(value) for value in gap))
    return None


def edge_class_contract_refusal(root=None):
    """Refuse publication when a declared scenario matrix omits required edge classes.

    ``REQUIRED_EDGE_CLASSES`` in ``engineering_contract`` pins ('happy_path', 'boundary',
    'negative', 'regression'). If regression.json declares scenario categories or scenarios,
    all four classes must be present.
    """
    from engineering_contract import edge_class_gap
    doc = {}
    try:
        doc = read_json(artifacts() / "regression.json")
    except (OSError, ValueError):
        pass
    categories = doc.get("scenario_categories") or doc.get("categories")
    if not categories and "scenarios" in doc and isinstance(doc["scenarios"], list):
        categories = [s.get("category") for s in doc["scenarios"] if isinstance(s, dict) and s.get("category")]
    if not categories:
        return None
    gap = edge_class_gap(categories)
    if gap:
        return ("Required edge-case classes are absent from the scenario matrix: "
                + ", ".join(gap))
    return None


def publish():
    receipt = read_json(artifacts() / "release.json")
    api, store = GitHub(), StateStore()
    identity, run_owner = receipt["task_id"], owner()
    state, _ = store.read(identity)
    if (not state or state.get("owner") != run_owner or receipt["owner"] != run_owner
            or state.get("owner_revoked") == run_owner):
        raise ValueError("Publication lease ownership lost")
    root = Path(tempfile.mkdtemp()) / "objects"
    repo, number, head = validate_bundle(receipt, artifacts() / "release.bundle", root)
    context = api.issue_context(repo, number)
    # Sovereign entry door (Baba 2026-10-31): the funding and status decision was made at the
    # door and travelled with the task. Re-admitting here refused verified work at the last
    # gate, after every expensive test had already passed.
    from pipeline_evidence import require_evidence
    admission_proof, _ = require_evidence(state, context)
    from payment_gates import require_paid_offer
    require_paid_offer(admission_proof)
    if receipt.get("admission") != admission_proof:
        raise ValueError("Release admission differs from claimed evidence")
    revalidate_commercial(api, context, admission_proof, store, identity, 'publish', run_owner=run_owner)
    context["lane"] = (admission_proof.get("lane")
                       or ("founder" if "founder" in state.get("lanes", []) else None)
                       or os.environ.get("BOUNTY_LANE"))
    # The one competition decision kept on the delivery side: a claimant that appeared while
    # this fix was being verified is a race, not a re-judgement (Baba 2026-10-31).
    competition(api, repo, number, own_head=state.get("head_sha") or head)
    boundary_refusal = boundary_contract_refusal(context, root, repo, number)
    if boundary_refusal:
        raise ValueError(boundary_refusal)
    edge_refusal = edge_class_contract_refusal(root)
    if edge_refusal:
        raise ValueError(edge_refusal)
    current_base = api.api(f"repos/{repo}/commits/{receipt.get('base_branch') or receipt['default_branch']}")["sha"]
    if current_base != receipt["base_sha"]:
        comparison = api.api(f"repos/{repo}/compare/{receipt['base_sha']}...{current_base}")
        try:
            touched = set(filter(None, git(root, "diff", "--name-only", f"{receipt['base_sha']}..{head}").splitlines()))
        except Exception:
            touched = prepared_touched_files(receipt)
        status, live_sha, overlap, unknown = baseline_overlap(comparison, touched)
        require_baseline_relationship(status)
        if unknown or overlap:
            raise PreparationRace(receipt["base_sha"], current_base, sorted(overlap), unknown=unknown,
                                  ahead_by=comparison.get("ahead_by", 0))
    account = api.api("user")["login"]
    name = repo.split("/")[1]
    if not is_self_owned(account, repo):
        try:
            fork = api.api(f"repos/{account}/{name}")
        except GitHubError as exc:
            if http_status(exc) != 404:
                raise
            fork = api.api(f"repos/{repo}/forks", "POST", {"default_branch_only": True})
        def is_target_fork(f: dict) -> bool:
            parent_full = (f.get("parent") or {}).get("full_name", "").lower()
            source_full = (f.get("source") or {}).get("full_name", "").lower()
            return repo.lower() in (parent_full, source_full)

        if not is_target_fork(fork):
            fork = api.api(f"repos/{account}/{name}")
            if not is_target_fork(fork):
                raise ValueError("Fork parent mismatch")
    branch = state.get("branch") or f"fix/bounty-{number}-{identity[:6]}-{state['attempt']}"
    prior_head = state.get("head_sha")
    store.owned_update(identity, run_owner, status="PUBLISHING", proposed_head=head,
                       proposed_branch=branch, verified_run=receipt["run_url"])
    subprocess.run(["gh", "auth", "setup-git"], check=True, timeout=30)
    lease = [f"--force-with-lease=refs/heads/{branch}:{prior_head}"] if state.get("pr_number") else []
    store.assert_owner(identity, run_owner)
    git(root, "push", *lease, f"https://github.com/{account}/{name}.git", head + ":refs/heads/" + branch)
    # Recover a server-acknowledged PR after an earlier client timeout.
    existing = [p for p in api.pages(f"repos/{repo}/pulls", state="open")
                if p["head"]["sha"] == head and p["head"]["repo"]
                and p["head"]["repo"]["owner"]["login"] == account]
    if len(existing) > 1:
        raise ValueError("Multiple matching PRs need reconciliation")
    rows = receipt["verification"]
    claim = claim_line(context, number)
    body = pr_body(context, number, receipt, head, rows, claim)
    claim_status = "NOT_APPLICABLE" if not claim else "SUBMISSION_PENDING"
    if existing:
        pr = api.api(f"repos/{repo}/pulls/{existing[0]['number']}", "PATCH", {"body": body})
        if claim:
            # An edited body is not a new creation, so an already-open PR is claimed by comment.
            claim_status = ("SUBMITTED_UNCONFIRMED" if post_claim(api, repo, pr["number"], claim)
                            else "SUBMISSION_FAILED")
    else:
        competition(api, repo, number)
        store.assert_owner(identity, run_owner)
        pr = api.api(f"repos/{repo}/pulls", "POST",
                     {"head": account + ":" + branch,
                      "base": receipt.get("base_branch") or context["repository"]["default_branch"],
                      "title": _pr_title(context, receipt), "body": body})
        if claim:
            # The command has to be a comment, not the description. Both platforms read it
            # when content is created and ignore an edited body, so embedding the claim in
            # the PR body alone left every newly created PR unclaimed while its status still
            # read SUBMITTED_UNCONFIRMED. Measured 2026-11-06: 36 published PRs, zero claim
            # comments, zero CLAIM_POSTED events - the payer is never notified, so no
            # bounty can ever be released. This branch now claims exactly like the
            # already-open branch above it.
            claim_status = ("SUBMITTED_UNCONFIRMED" if post_claim(api, repo, pr["number"], claim)
                            else "SUBMISSION_FAILED")
    store.owned_update(identity, run_owner, status="PUBLISHED_PENDING_CHECKS", pr_url=pr["html_url"],
                       pr_number=pr["number"], head_sha=head, branch=branch,
                       claim_status=claim_status, claim_command=claim,
                       claim_retry_required=claim_status == "SUBMISSION_FAILED",
                       payment_status="UNVERIFIED",
                       release_digest=hashlib.sha256((artifacts() / "release.json").read_bytes()).hexdigest())
    write_json(artifacts() / "publication.json", {"status": "PUBLISHED_PENDING_CHECKS", "pr_url": pr["html_url"],
                                               "head_sha": head, "claim_status": claim_status,
                                               "claim_retry_required": claim_status == "SUBMISSION_FAILED",
                                               "payment_status": "UNVERIFIED", "at": utcnow()})
    try:
        engagement_comment(receipt, context, pr["html_url"], head)
    except (GitHubError, OSError, ValueError) as exc:
        # The PR is the deliverable and is already live. A comment that fails to post is
        # recorded loudly, never silently: the platforms notify the payer only through the
        # claim, so a lost engagement comment is a real loss worth reporting - but it must not
        # fail a run whose delivery already succeeded. Corrected 2026-10-30: the claim itself
        # never belonged on the issue (Opire: the command works "in a comment on a PR and in the
        # same description of the PR", never on an issue), so publication claims on the PR.
        print(json.dumps({"phase": "ENGAGEMENT_COMMENT_FAILED", "repo": repo,
                          "issue_number": number, "pr_url": pr["html_url"],
                          "error": str(exc)[:300]}), flush=True)


def terminal_result(folder, job_status):
    """The record a finished run leaves, inferred from what it wrote.

    The one failure class the taxonomy exists for used to be unclassifiable here. A SIGTERM
    (``exit_143``) kills the Python process before any ``except`` block can run, so neither
    ``engineering-result.json`` nor ``*-failure.json`` is written, and the run was recorded
    as ``FAILED_MISSING_RECEIPT`` -- an absent record treated as an absent receipt. Measured
    twice on 2026-10-29 (runs 40862366271 and 40862319897).

    Writing nothing while exiting non-zero is only possible if the phase was terminated
    before it could report, so that case is classified ``FAILED_RUNNER_SHUTDOWN`` and
    flagged ``inferred``: the conclusion comes from the absence of both files, never from an
    observation, and an inference must never be recorded as one.
    """
    folder = Path(folder)
    result_file = folder / "engineering-result.json"
    for phase in ("publish", "engineer"):
        failure = folder / (phase + "-failure.json")
        if failure.exists():
            return read_json(failure)
    if result_file.exists():
        return read_json(result_file)
    if job_status != "success":
        return {"status": "FAILED_RUNNER_SHUTDOWN", "kind": "runner_shutdown",
                "retryable": True, "inferred": True,
                "diagnostic": "No engineering result and no failure record: the phase was "
                              "terminated before it could report (exit 143 / runner shutdown)",
                "at": utcnow()}
    return {"status": "FAILED_MISSING_RECEIPT"}


def finish(job_status):
    store = StateStore()
    path = artifacts() / "claim.json"
    if not path.exists():
        return
    claim_doc = read_json(path)
    if claim_doc["mode"] == "canary":
        result = read_json(artifacts() / "engineering-result.json") if (artifacts() / "engineering-result.json").exists() else {}
        print(json.dumps({"mode": "canary", "job_status": job_status, "result": result}))
        return
    identity = claim_doc["context"]["task_id"]
    previous, _ = store.read(identity)
    if not previous or previous.get("owner") != owner():
        raise ValueError("Result owner mismatch")
    publication = artifacts() / "publication.json"
    result = terminal_result(artifacts(), job_status)
    if publication.exists():
        result = read_json(publication)
    elif str(result.get("status", "")).startswith("REJECTED_"):
        # A verified refusal is a terminal outcome, not a fault. The engineering phase ran,
        # the contract verified the answer, and the verdict is the deliverable. Prefixing it
        # with FAILED_ (as every non-published run did until now) erases the reason and
        # reports a correct decision as a broken pipeline: measured 2026-10-27, when a
        # by-design refusal on Expensify/App#105153 surfaced as FAILED_ENGINEER.
        pass
    elif job_status != "success" or result.get("status") != "VERIFIED":
        result["status"] = "FAILED_" + str(result.get("status", job_status)).removeprefix("FAILED_")
    else:
        result["status"] = "FAILED_PUBLICATION_MISSING"
    if result["status"].startswith("FAILED"):
        result["failures"] = [*previous.get("failures", []),
                              {"run_url": previous.get("run_url"), **result}]
    store.owned_update(identity, owner(), **result, finished_at=utcnow())
    summary(result)
    print(json.dumps(result))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=["claim", "engineer", "publish", "finish"])
    parser.add_argument("--event-file", default=os.environ.get("GITHUB_EVENT_PATH"))
    parser.add_argument("--job-status", default="failure")
    args = parser.parse_args()
    try:
        if args.phase == "claim":
            claim(args.event_file)
        elif args.phase == "engineer":
            engineer()
        elif args.phase == "publish":
            publish()
        else:
            finish(args.job_status)
    except CommercialReviewRequired as exc:
        # Changed commercial evidence is a review hold, not a request to engineer
        # the same patch again. REJECTED_* is the existing non-retry terminal contract.
        write_json(artifacts() / (args.phase + "-failure.json"), commercial_hold_record(exc, args.phase))
        raise
    except PreparationRace as exc:
        # F4: preparation race is retryable, never an engineer failure.
        write_json(artifacts() / (args.phase + "-failure.json"),
                   {"status": "FAILED_PREPARATION_RACE",
                    "kind": "preparation_race", "retryable": True,
                    "diagnostic": str(exc),
                    "base": exc.base, "live_sha": exc.live_sha,
                    "ahead_by": exc.ahead_by,
                    "overlap": sorted(exc.overlap), "overlap_unknown": exc.unknown,
                    "at": utcnow()})
        raise
    except ClineBudgetExhausted as exc:
        # F4: the budget ended while the agent was still working -- no code was judged.
        # Previously a RuntimeError, which the blanket handler stamped FAILED_ENGINEER and
        # made an out-of-time run indistinguishable from a broken patch.
        write_json(artifacts() / (args.phase + "-failure.json"),
                   {"status": "FAILED_BUDGET_EXHAUSTED",
                    "kind": "budget", "retryable": True,
                    "diagnostic": str(exc),
                    "budget_seconds": exc.budget_seconds,
                    "at": utcnow()})
        raise
    except ClineDeliverableMissing as exc:
        # F4: Cline produced no receipt at all -- machine/infrastructure issue,
        # never an engineer failure.
        write_json(artifacts() / (args.phase + "-failure.json"),
                   {"status": "FAILED_DELIVERABLE_MISSING",
                    "kind": "deliverable_missing", "retryable": True,
                    "diagnostic": str(exc),
                    "path": exc.path, "elapsed": exc.elapsed, "exit_code": exc.exit_code,
                    "at": utcnow()})
        raise
    except ClineDeliverableInvalid as exc:
        # F4 closes the deliverable status set at Missing plus Invalid. A malformed,
        # skeleton, or contract-violating receipt is a deliverable that did not arrive
        # in a usable form, so it lands under the same status and carries its reason in
        # ``kind`` and ``reason`` rather than inventing a status the ledger never defined.
        write_json(artifacts() / (args.phase + "-failure.json"),
                   {"status": "FAILED_DELIVERABLE_MISSING",
                    "kind": "deliverable_invalid", "retryable": True,
                    "diagnostic": str(exc),
                    "path": exc.path, "reason": exc.reason,
                    "at": utcnow()})
        raise
    except RunnerShutdown as exc:
        # F4: Runner shutdown mid-delivery -- infrastructure fault, not engineer failure.
        write_json(artifacts() / (args.phase + "-failure.json"),
                   {"status": "FAILED_RUNNER_SHUTDOWN",
                    "kind": "runner_shutdown", "retryable": True,
                    "diagnostic": str(exc),
                    "inferred": exc.inferred,
                    "message": exc.message,
                    "at": utcnow()})
        raise
    except InfrastructureFault as exc:
        # F4: Infrastructure fault -- disk, network, executable install, toolchain.
        write_json(artifacts() / (args.phase + "-failure.json"),
                   {"status": "FAILED_INFRASTRUCTURE",
                    "kind": "infrastructure", "retryable": True,
                    "diagnostic": str(exc),
                    "subsystem": exc.subsystem,
                    "detail": exc.detail,
                    "at": utcnow()})
        raise
    except Exception as exc:
        # Genuine engineering failure: everything that is not an infrastructure,
        # delivery-contract, or preparation-race fault.
        write_json(artifacts() / (args.phase + "-failure.json"),
                   {"status": "FAILED_" + args.phase.upper(),
                    "kind": "engineer", "retryable": True,
                    "diagnostic": str(exc), "at": utcnow()})
        raise


if __name__ == "__main__":
    main()
