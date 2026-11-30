"""Turn a proven delivery into a pull request, but only after a person says yes.

Element two never opens a pull request. It has no business acting under someone else's name in
someone else's repository, and a PR is the one artifact here that cannot be taken back quietly - it
lands on a maintainer's desk, it is public, and a bad one costs reputation that took years to build.

So submission is split in two, and both halves check facts rather than opinions:

    prepare   collect what the PR would be: repository, issue, branch, title, body, the patch as it
              would apply to the CURRENT upstream, the CI run that proves it, the detector verdict.
              Write it to a plan file and print its sha256.

    approve   only runs when the sha256 of the plan is handed back explicitly. Execute the plan:
              fork if needed, apply, push, open the PR, record the receipt (url + number).

    py scripts/open_world_submit.py --workspace <ws>                     # prepare, print the hash
    py scripts/open_world_submit.py --workspace <ws> --approve <sha> --by "name"

Refusals name the fact that is missing. A plan cannot be executed after it changes, because the hash
it was approved under no longer matches.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import evidence_harness
import open_world_payment
import open_world_pipeline

PLAN_FILE = "submission-plan.json"
SUBMISSIONS = "submissions.jsonl"
# IssueHunt mirrors the GitHub issue at oss.issuehunt.io/r/<owner>/<repo>/issues/<n>;
# both forms must resolve to the GitHub upstream or route-back refuses every IssueHunt row.
ISSUE_IN_URL = re.compile(
    r"https?://(?:github\.com|(?:oss\.)?issuehunt\.io/r)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/issues/(\d+)",
    re.IGNORECASE,
)


SUBMIT_ACCOUNT = os.environ.get("GH_SUBMIT_ACCOUNT", "niloydassana-maker")

# Repositories whose upstream PRs are on hold by operator decision: the change may be real, the
# timing is not. Refusing loudly is better than a silent allowance, and the override is explicit.
HOLD_REPOSITORIES = {
    "ayush441-python/auren": ("every external check fails (Vercel) and 40 competing PRs are open; "
                              "hold until Vercel is authorized (2026-11-30)"),
}


def held_repository(repository):
    """Return the hold reason for a repository, or an empty string when it may receive a PR."""
    return HOLD_REPOSITORIES.get(str(repository or "").strip().lower(), "")


def submit_token():
    """The account that opens pull requests, whatever the machine's active gh account is.

    Measured 2026-11-15: the repository and its pushes moved to the account that runs the pipeline,
    and `gh` follows whichever account is active in the keyring. A pull request opened under that
    identity would arrive in our name and then be disowned in review, which is the one mistake this
    file exists to prevent. So the submitter's token is resolved explicitly, never inherited.
    """
    token = os.environ.get("GH_SUBMIT_TOKEN")
    if token:
        return token.strip()
    try:
        # Same UTF-8 pin as _run: the host locale must never decide whether a token can be read.
        done = subprocess.run(["gh", "auth", "token", "--user", SUBMIT_ACCOUNT],
                              capture_output=True, encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout or "").strip() if done.returncode == 0 else ""


_TOKEN = None


def _identity_env():
    """The environment every gh and git call in this file runs under."""
    global _TOKEN
    if _TOKEN is None:
        _TOKEN = submit_token()
    environment = dict(os.environ)
    if _TOKEN:
        environment["GH_TOKEN"] = _TOKEN
        environment["GITHUB_TOKEN"] = _TOKEN
    return environment


def _run(command, cwd=None, timeout=120):
    try:
        # Decode as UTF-8 explicitly: text=True uses the host locale, and on a cp1252 Windows box a
        # single UTF-8 byte in `gh` output killed the reader thread and handed back stdout=None.
        done = subprocess.run(command, cwd=cwd, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=timeout, env=_identity_env())
        return done.returncode, (done.stdout or "").strip(), (done.stderr or "").strip()
    except (OSError, subprocess.SubprocessError) as problem:
        return 1, "", str(problem)


VOLATILE_PLAN_FIELDS = ("sha256", "prepared_at")


def _plan_hash(plan):
    """The hash a person approves: everything in the plan that would change what gets sent.

    The timestamp is excluded deliberately. Measured 2026-11-13: it was inside the hash, so preparing
    the same plan twice produced two different hashes and an approval could never match a re-run.
    """
    body = {key: value for key, value in plan.items() if key not in VOLATILE_PLAN_FIELDS}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def upstream_from(workspace):
    """Repository and issue the delivery answers, taken from what the row already says."""
    report_path = os.path.join(workspace, "delivery-report.json")
    item_path = os.path.join(workspace, "WORK_ITEM.json")
    report = {}
    item = {}
    for path, target in ((report_path, "report"), (item_path, "item")):
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as handle:
                    loaded = json.load(handle)
                if target == "report":
                    report = loaded if isinstance(loaded, dict) else {}
                else:
                    item = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                pass
    candidates = [
        str(((report.get("route") or {}) if isinstance(report.get("route"), dict) else {}).get("repository") or ""),
        str(((item.get("source") or {}) if isinstance(item.get("source"), dict) else {}).get("url") or ""),
    ]
    for candidate in candidates:
        match = ISSUE_IN_URL.search(candidate)
        if match:
            return {"repository": match.group(1) + "/" + match.group(2), "issue": int(match.group(3)),
                    "evidence": candidate}
    for candidate in candidates:
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", candidate.strip()):
            return {"repository": candidate.strip(), "issue": None, "evidence": candidate}
    return {"repository": "", "issue": None, "evidence": ""}


def message_body(workspace):
    for name in ("message.md", "PR.md", "proposal.md"):
        path = os.path.join(workspace, name)
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read().strip()
            if text:
                return text
    return ""


def patch_applies(patch_text, repository):
    """Does this patch still apply to the project as it stands right now?

    A patch written against a clone an hour ago can be stale the moment a maintainer merges anything
    touching the same lines. Checking that here is the difference between a PR that merges and a PR
    that starts with a conflict marker in CI.
    """
    import tempfile
    with tempfile.TemporaryDirectory() as scratch:
        code, out, err = _run(["git", "clone", "--quiet", "--depth", "1",
                               "https://github.com/" + repository + ".git", "src"], cwd=scratch, timeout=300)
        if code:
            return {"applies": False, "why": "could not clone upstream: " + (err or out)[-300:]}
        code, out, err = _run(["git", "apply", "-p1", "--check", "-"], cwd=os.path.join(scratch, "src"))
        if code:
            # --check needs the patch on stdin, so retry the honest way with a file.
            patch_path = os.path.join(scratch, "delivery.patch")
            with open(patch_path, "w", encoding="utf-8") as handle:
                handle.write(patch_text)
            code, out, err = _run(["git", "apply", "-p1", "--check", patch_path],
                                  cwd=os.path.join(scratch, "src"))
        return {"applies": code == 0, "why": "" if code == 0 else (err or out)[-400:]}


def prepare(workspace, title=None, allow_local_verified=False):
    """Collect the facts a person would want before saying yes to this PR."""
    workspace = os.path.abspath(workspace)
    refusal = []
    report_path = os.path.join(workspace, "delivery-report.json")
    if not os.path.exists(report_path):
        return {"status": "REFUSED", "why": ["no delivery-report.json in this workspace"]}
    try:
        with open(report_path, encoding="utf-8") as handle:
            report = json.load(handle)
    except ValueError as problem:
        return {"status": "REFUSED", "why": ["unreadable delivery-report.json: " + str(problem)]}
    if report.get("action") != "delivered":
        refusal.append("the engine's last word was " + str(report.get("action")) + ", not delivered")

    prepared = open_world_pipeline.prepare_publication(workspace, report)
    patch_path = os.path.join(prepared["path"], "delivery.patch")
    patch_text = ""
    if prepared.get("mode") == "patch" and os.path.exists(patch_path):
        with open(patch_path, encoding="utf-8", errors="replace") as handle:
            patch_text = handle.read()
    else:
        refusal.append("this delivery is not a patch, so there is no change to propose upstream")

    body = message_body(workspace)
    if not body.strip():
        refusal.append("no message.md: a pull request without words for the maintainer is noise")

    hygiene = open_world_pipeline.delivery_hygiene.scan(prepared["path"])
    if not hygiene.get("clean"):
        refusal.append("the published tree is not clean: " + json.dumps(hygiene.get("rewrite") or
                                                                      hygiene.get("strip"))[:200])
    text_problems = []
    if body:
        text_problems.extend(
            f"message.md:{line_no} {line_txt}"
            for line_no, line_txt in open_world_pipeline.delivery_hygiene.attribution_hits("message.md", body)
        )
        text_problems.extend(open_world_pipeline.delivery_hygiene.message_problems(body))
    if text_problems:
        refusal.append("the pull request message carries tool attribution or prose: "
                       + "; ".join(text_problems)[:200])

    verification_path = os.path.join(workspace, open_world_pipeline.VERIFICATION_FILE)
    ci = None
    local_verified = False
    if os.path.exists(verification_path):
        try:
            with open(verification_path, encoding="utf-8") as handle:
                verification = json.load(handle)
            ci = verification.get("ci")
            if verification.get("refusal"):
                refusal.append("the host withheld this delivery: " + str(verification.get("refusal")))
            elif verification.get("receipts"):
                local_verified = True
        except ValueError:
            refusal.append("unreadable host verification")
    if isinstance(ci, dict):
        if ci.get("status") != "PASSED":
            refusal.append("no green delivery build is recorded for this workspace")
    elif not (allow_local_verified and local_verified):
        refusal.append("no green delivery build is recorded for this workspace")

    evidence_markdown = ""
    evidence_markdown_path = os.path.join(workspace, evidence_harness.EVIDENCE_MARKDOWN)
    if os.path.exists(evidence_markdown_path):
        with open(evidence_markdown_path, encoding="utf-8", errors="replace") as handle:
            evidence_markdown = handle.read().strip()
    evidence_path = os.path.join(workspace, evidence_harness.EVIDENCE_FILE)
    evidence = None
    if os.path.exists(evidence_path):
        try:
            with open(evidence_path, encoding="utf-8") as handle:
                evidence = json.load(handle)
        except ValueError:
            evidence = None
        measured = str((evidence or {}).get("status") or "")
        if measured in ("REGRESSION", "STILL_BROKEN"):
            refusal.append("the patch makes the project's own check %s: %s"
                           % (measured.lower().replace("_", " "),
                              str((evidence or {}).get("why"))[:160]))
        if measured == "FIXED" and evidence_markdown:
            body = body.rstrip() + chr(10) + chr(10) + evidence_markdown
        if measured == "NO_DIFFERENCE":
            evidence = dict(evidence, note="the check passed before the patch too, so it does not "
                                           "demonstrate the change")

    upstream = upstream_from(workspace)
    if not upstream["repository"]:
        refusal.append("no upstream repository could be read from the row or the issue URL")

    freshness = {"applies": False, "why": "not checked"}
    if upstream["repository"] and patch_text:
        freshness = patch_applies(patch_text, upstream["repository"])
        if not freshness.get("applies"):
            refusal.append("the patch does not apply to upstream as it stands: "
                           + str(freshness.get("why"))[:200])

    chosen = title or (((report.get("work") or {}) if isinstance(report.get("work"), dict) else {}).get("title"))
    chosen = chosen or (((report.get("task") or {}) if isinstance(report.get("task"), dict) else {}).get("title"))
    title = str(chosen or "").strip()
    if not title:
        title = _subject(body)
    if title and (
        open_world_pipeline.delivery_hygiene.attribution_hits("title", title)
        or open_world_pipeline.delivery_hygiene.message_problems(title)
    ):
        refusal.append("the pull request title triggers the delivery hygiene gate")
    branch = "bounty/" + re.sub(r"[^a-z0-9-]+", "-", str(upstream.get("issue") or
                                                         os.path.basename(workspace)).lower())[:40].strip("-")
    plan = {
        "workspace": workspace,
        "repository": upstream["repository"],
        "issue": upstream["issue"],
        "issue_evidence": upstream["evidence"],
        "branch": branch,
        "title": title,
        "body": body,
        "patch_bytes": len(patch_text),
        "patch_applies": freshness.get("applies"),
        "evidence": ({"status": evidence.get("status"), "command": evidence.get("command"),
                      "why": evidence.get("why"), "note": evidence.get("note")}
                     if evidence else None),
        "ci": ci,
        "publication": (report.get("work") or {}).get("artifact") if isinstance(report.get("work"), dict) else None,
        "refusals": refusal,
        "prepared_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "status": "REFUSED" if refusal else "READY",
    }
    plan["sha256"] = _plan_hash(plan)
    with open(os.path.join(workspace, PLAN_FILE), "w", encoding="utf-8") as handle:
        json.dump(plan, handle, indent=1, ensure_ascii=False)
    return plan


def _subject(text, limit=72):
    """A pull request title reads like a commit subject, not like the first line of a letter.

    Measured 2026-11-13: taking the first line of the message produced
    "This adds real GmsCore endpoints for the three services Google Messages " - truncated mid-word,
    which is the kind of title a maintainer reads as careless.
    """
    for line in text.splitlines():
        clean = line.strip().lstrip("#").lstrip("-").strip()
        if not clean or clean.startswith("I ") is False and len(clean) < 12:
            continue
        sentence = re.split(r"(?<=[.!?])\s", clean)[0]
        if len(sentence) <= limit:
            return sentence.rstrip(".")
        cut = sentence[:limit]
        if " " in cut:
            cut = cut[:cut.rindex(" ")]
        return cut.rstrip(" ,;:-")
    return "delivery"


def execute(workspace, approved_hash, by, dry_run=False):
    """Carry out the plan a person approved, by hash."""
    workspace = os.path.abspath(workspace)
    plan_path = os.path.join(workspace, PLAN_FILE)
    if not os.path.exists(plan_path):
        return {"status": "REFUSED", "why": "no plan: run prepare first"}
    with open(plan_path, encoding="utf-8") as handle:
        plan = json.load(handle)
    if plan.get("status") != "READY":
        return {"status": "REFUSED", "why": "the plan is not ready: " + json.dumps(plan.get("refusals"))}
    if _plan_hash(plan) != plan.get("sha256"):
        return {"status": "REFUSED", "why": "the plan changed since it was written; prepare it again"}
    if approved_hash != plan.get("sha256"):
        return {"status": "REFUSED",
                "why": "the approval does not match this plan; hand back the sha256 printed by prepare"}
    if not str(by or "").strip():
        return {"status": "REFUSED", "why": "an approval must name the person giving it"}

    repository = plan["repository"]
    hold = held_repository(repository)
    if hold and not os.environ.get("ALLOW_HELD_REPO"):
        return {"status": "REFUSED", "why": "repository is on hold: " + hold}
    if dry_run:
        return {"status": "DRY_RUN", "would": {
            "fork": repository,
            "push_branch": plan["branch"],
            "open_pull_request": {"repository": repository, "title": plan["title"],
                                  "issue": plan.get("issue"),
                                  "body_chars": len(pull_request_body(plan) or "")}},
            "changes": "none: nothing remote was touched"}
    start_receipt = {"plan": plan.get("sha256"), "repository": repository, "issue": plan.get("issue"),
                     "approved_by": by, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    fork = fork_for(repository)
    if not fork.get("ok"):
        return {"status": "FAILED", "receipt": start_receipt, "why": fork.get("why")}
    # Reuse the pull request that already carries this issue: a retry must update it, never twin it.
    existing = find_open_pull_request(repository, fork.get("owner"), plan.get("issue"), plan["branch"])
    target_branch = (existing or {}).get("headRefName") or plan["branch"]
    pushed = push_branch(workspace, fork["clone_url"], target_branch)
    if not pushed.get("ok"):
        return {"status": "FAILED", "receipt": start_receipt, "why": pushed.get("why")}
    if existing:
        opened = {"status": "EXISTS", "url": existing.get("url"), "number": existing.get("number"),
                  "why": "one open pull request already covers this issue; it was updated"}
    else:
        opened = open_pull_request(repository, fork["owner"], plan,
                                   same_repository=bool(fork.get("same_repository")))
    # A pull request that exists is a claim that exists. Record it on the money side, at the state
    # the evidence supports - submitted, never accepted or settled, because nobody has agreed yet.
    claim = {}
    if opened.get("status") in ("OPENED", "EXISTS") and opened.get("url"):
        claim = open_world_payment.transition(
            workspace, "submitted", evidence=opened.get("url"),
            note="opened by " + str(by))
    receipt = dict(start_receipt, **{"fork": fork["clone_url"], "branch": plan["branch"],
                                     "claim": claim.get("status"),
                                     "pull_request": opened.get("url"),
                                     "number": opened.get("number"),
                                     "outcome": opened.get("status")})
    record(workspace, receipt)
    return {"status": opened.get("status"), "receipt": receipt, "why": opened.get("why")}


def fork_for(repository):
    """Where the branch is pushed: our own fork, or the repository itself if it is ours.

    A repository we own is not forked - GitHub will not fork your own repo, and pushing a branch
    straight into it is how a same-repository pull request is made. That path is also the only safe
    way to smoke-test submission: no stranger is notified, and the change can be deleted afterwards.
    """
    me = _gh_json(["api", "user", "--jq", ".login"])
    if not me:
        return {"ok": False, "why": "gh is not authenticated, so no branch can be pushed"}
    owner = me
    if repository.split("/")[0] == me:
        return {"ok": True, "owner": me, "same_repository": True,
                "clone_url": "https://github.com/" + repository + ".git"}
    code, out, err = _run(["gh", "repo", "view", owner + "/" + repository.split("/")[1], "--json", "name"])
    if code != 0:
        code, out, err = _run(["gh", "repo", "fork", repository, "--clone=false"], timeout=300)
        if code != 0 and "already exists" not in (err or "").lower():
            return {"ok": False, "why": "could not fork " + repository + ": " + (err or out)[-300:]}
    return {"ok": True, "owner": owner,
            "clone_url": "https://github.com/" + owner + "/" + repository.split("/")[1] + ".git"}


def push_branch(workspace, clone_url, branch):
    """Apply the delivery patch to the fork and push one branch."""
    import tempfile
    with open(os.path.join(workspace, "delivery-report.json"), encoding="utf-8") as handle:
        report = json.load(handle)
    prepared = open_world_pipeline.prepare_publication(workspace, report)
    patch_path = os.path.join(prepared["path"], "delivery.patch")
    if not os.path.exists(patch_path):
        return {"ok": False, "why": "the delivery has no patch to push"}
    with tempfile.TemporaryDirectory() as scratch:
        code, out, err = _run(["git", "clone", "--quiet", clone_url, "fork"], cwd=scratch, timeout=300)
        if code:
            return {"ok": False, "why": "could not clone the fork: " + (err or out)[-300:]}
        target = os.path.join(scratch, "fork")
        code, out, err = _run(["git", "checkout", "-q", "-B", branch], cwd=target)
        if code:
            return {"ok": False, "why": "could not create the branch: " + (err or out)[-200:]}
        code, out, err = _run(["git", "apply", "-p1", patch_path], cwd=target)
        if code:
            return {"ok": False, "why": "the patch no longer applies to the fork: " + (err or out)[-300:]}
        _run(["git", "add", "-A"], cwd=target)
        code, out, err = _run(["git", "-c", "user.email=bounty@local", "-c", "user.name=bounty",
                               "commit", "-q", "-m", "delivery of the proposed change"], cwd=target)
        if code and "nothing to commit" not in (out + err).lower():
            return {"ok": False, "why": "could not commit: " + (err or out)[-300:]}
        # The token travels in the environment, not in argv: the credential helper reads GH_TOKEN
        # so the branch lands in the submitter's fork even when another account is active here.
        helper = '!f() { echo username=x-access-token; echo "password=${GH_TOKEN}"; }; f'
        code, out, err = _run(["git", "-c", "credential.helper=", "-c",
                               "credential.helper=" + helper,
                               "push", "-q", "-f", clone_url,
                               "HEAD:refs/heads/" + branch],
                              cwd=target, timeout=300)
        if code:
            return {"ok": False, "why": "push to the fork failed: " + (err or out)[-300:]}
    return {"ok": True}


def pull_request_body(plan):
    """The message, plus a plain reference so the conversation on the issue stays connected."""
    # The approval is of a plan, and the plan is what was approved: whatever the person read -
    # the message and the measured difference - is what the pull request says.
    text = str(plan.get("body") or "").strip()
    if not text:
        body_path = os.path.join(plan["workspace"], "message.md")
        if not os.path.exists(body_path):
            return None
        with open(body_path, encoding="utf-8", errors="replace") as handle:
            text = handle.read().strip()
    if plan.get("issue"):
        text += chr(10) + chr(10) + "Refs #" + str(plan["issue"]) + chr(10)

    return text


def existing_pull_request(pull_requests, fork_owner, issue, branch):
    """Pick the open PR that already carries this work, so a retry updates it instead of twinning it.

    The head branch alone is not enough: one shard opened #374 from `add-recompose-examples` and the
    next opened #375 from `bounty/46`, both for issue #46, because the lookup only knew its own
    branch name. Matching on the issue reference as well, restricted to our own fork, closes that
    hole without ever adopting another contributor's pull request.
    """
    owner = str(fork_owner or "").lower()
    token = re.compile(r"(?<![\w#])#%d(?!\d)" % int(issue)) if issue else None
    for pull in pull_requests or []:
        if not isinstance(pull, dict):
            continue
        if str(pull.get("state") or "OPEN").upper() != "OPEN":
            continue
        head_owner = ((pull.get("headRepositoryOwner") or {}).get("login") or "").lower()
        head_branch = pull.get("headRefName") or ""
        if branch and head_branch == branch and head_owner in ("", owner):
            return pull
        if token and owner and head_owner == owner:
            if token.search(str(pull.get("body") or "") + " " + str(pull.get("title") or "")):
                return pull
    return None


def find_open_pull_request(repository, fork_owner, issue, branch):
    """Ask GitHub which pull request already covers this issue, if any."""
    pulls = _gh_json(["pr", "list", "--repo", repository, "--state", "open",
                      "--json", "url,number,headRefName,headRepositoryOwner,body,title,state",
                      "--limit", "50"])
    return existing_pull_request(pulls if isinstance(pulls, list) else [], fork_owner, issue, branch)


def open_pull_request(repository, fork_owner, plan, same_repository=False):
    """Open the PR itself, with the message as the body."""
    import tempfile
    body = pull_request_body(plan)
    if not body:
        return {"status": "FAILED", "why": "no message.md to use as the pull request body"}
    with tempfile.TemporaryDirectory() as scratch:
        body_path = os.path.join(scratch, "body.md")
        with open(body_path, "w", encoding="utf-8") as handle:
            handle.write(body)
        head = plan["branch"] if same_repository else fork_owner + ":" + plan["branch"]
        command = ["gh", "pr", "create", "--repo", repository,
                   "--head", head, "--title", plan["title"], "--body-file", body_path]
        code, out, err = _run(command, timeout=300)
    if code:
        if "already exists" in (err or "").lower():
            head = plan["branch"] if same_repository else fork_owner + ":" + plan["branch"]
            existing = _gh_json(["pr", "list", "--repo", repository, "--head", head,
                                 "--json", "url,number", "--limit", "1"])
            if existing:
                return {"status": "EXISTS", "url": existing[0].get("url"), "number": existing[0].get("number")}
        return {"status": "FAILED", "why": (err or out)[-400:]}
    return {"status": "OPENED", "url": out.splitlines()[-1] if out else "", "number": _number_from(out)}


def _number_from(text):
    match = re.search(r"/pull/(\d+)", text or "")
    return int(match.group(1)) if match else None


def _gh_json(arguments):
    code, out, _err = _run(["gh", *arguments], timeout=60)
    if code:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return out or None


def record(workspace, receipt):
    path = os.path.join(workspace, SUBMISSIONS)
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(receipt, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="Propose a proven delivery upstream, with approval.")
    parser.add_argument("--workspace", required=True, help="the delivery workspace")
    parser.add_argument("--title", help="the pull request subject; the approval covers this wording")
    parser.add_argument("--approve", help="the sha256 printed by prepare; without it, nothing is sent")
    parser.add_argument("--by", help="the person granting approval")
    parser.add_argument("--dry-run", action="store_true",
                        help="with --approve: print what would happen and touch nothing")
    parser.add_argument("--allow-local-verified", action="store_true",
                        help="accept host verification receipts when no CI status was recorded")
    arguments = parser.parse_args(argv)
    if not arguments.approve:
        plan = prepare(arguments.workspace, title=arguments.title,
                       allow_local_verified=arguments.allow_local_verified)
        print(json.dumps(plan, indent=1, ensure_ascii=False))
        return 0 if plan.get("status") == "READY" else 1
    # Approving must not rebuild the plan: the hash was given for the plan as it stands.
    plan_path = os.path.join(os.path.abspath(arguments.workspace), PLAN_FILE)
    if not os.path.exists(plan_path):
        plan = prepare(arguments.workspace, title=arguments.title,
                       allow_local_verified=arguments.allow_local_verified)
        print(json.dumps(plan, indent=1, ensure_ascii=False))
        return 1
    result = execute(arguments.workspace, arguments.approve, arguments.by,
                     dry_run=arguments.dry_run)
    print(json.dumps(result, indent=1, ensure_ascii=False))
    return 0 if result.get("status") in ("OPENED", "EXISTS") else 1


if __name__ == "__main__":
    sys.exit(main())
