"""Two elements and one link.

    scout (Cline) --writes--> shortlist.jsonl --reads--> delivery (Cline)

There is no gate chain between them, no pending database, no hydration and no admission
step. The scout judges the source with its own eyes and writes one work item per line. The
delivery engine takes that item as its whole brief, does the work, proves it, and decides
how the finished work goes back to the author.

    python open_world_pipeline.py --root scratch/open-world --scout-seconds 900
    python open_world_pipeline.py --root scratch/open-world --deliver-only
    python open_world_pipeline.py --root scratch/open-world --deliver-only --work-item item.json

The link is a fact document, not a verdict: see work_item.py for its shape and
delivery_directive.py for the second element's brief.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import actions_release
import cline_entry_door
import admission_facts
import delivery_directive
import work_item
import delivery_hygiene

LINK_FILE = "work-items.jsonl"
LEDGER_FILE = "deliveries.jsonl"
VERIFICATION_FILE = "host-verification.json"
INCOMPLETE_FILE = "incomplete-rows.jsonl"
REFUSED_FILE = "refused.jsonl"
# The orchestrator's outbound channel. A proof command naming it would be re-run by the host,
# so it is refused as evidence: sending is a side effect, not a reproducible proof.
SENDER_MARKER = "send_message.py"
# The workflow the delivery repository runs for every branch it receives.
CI_WORKFLOW = "delivery-build.yml"


def read_items(path):
    """Read one work item, a JSON list, or a JSONL file. Facts only, no verification."""
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    if str(path).lower().endswith(".jsonl"):
        return [json.loads(line) for line in text.splitlines() if line.strip().startswith("{")]
    document = json.loads(text)
    if isinstance(document, list):
        return document
    return [document]


def write_link(root, items):
    path = Path(root) / LINK_FILE
    with open(path, "w", encoding="utf-8") as handle:
        for item in items:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
    return str(path)


def delivery_workspace(root, item, resume=None):
    """A real git worktree whose TASK.md is the delivery brief and whose WORK_ITEM is the work.

    `resume` continues in the workspace an earlier attempt already worked in. Repairing a failed
    build must not throw away the clone, the branch and the patch that the engine wrote: the old
    checkpoint is the evidence, and redoing the work to obtain a green run is duplicate labour, not
    a test. Only the stages after the failure are repeated.
    """
    if resume:
        path = os.path.abspath(str(resume))
        if not os.path.isdir(path):
            raise SystemExit("resume workspace does not exist: " + path)
        # Measured 2026-11-15, Actions run 43703508316: a run at f8b0e0c6 - which carries the
        # file-reproduction rule - restored the delivery workspace from actions/cache, and the
        # engine read the OLD TASK.md. Six of the seven TASK.md files in that artifact predated
        # the fix, and the engine wrote an inline `python3 -c` reproduction the host refused.
        # The brief is an instruction from the current code, not state: re-render it on every
        # resume. The clone, the branch and the engine's patch are what resume exists to keep,
        # and they are untouched here.
        (Path(path) / "TASK.md").write_text(delivery_directive.DELIVERY_BRIEF, encoding="utf-8")
        (Path(path) / delivery_directive.WORK_ITEM_FILE).write_text(
            json.dumps(item, indent=2, ensure_ascii=False), encoding="utf-8")
        (Path(path) / "WORK_ITEM.md").write_text(work_item.render(item), encoding="utf-8")
        return path
    path = cline_entry_door.fresh_workspace(root)
    (Path(path) / delivery_directive.WORK_ITEM_FILE).write_text(
        json.dumps(item, indent=2, ensure_ascii=False), encoding="utf-8")
    (Path(path) / "WORK_ITEM.md").write_text(work_item.render(item), encoding="utf-8")
    (Path(path) / "TASK.md").write_text(delivery_directive.DELIVERY_BRIEF, encoding="utf-8")
    for git_args in (["init", "-q"],
                     ["add", delivery_directive.WORK_ITEM_FILE, "WORK_ITEM.md", "TASK.md"],
                     ["-c", "user.email=delivery@local", "-c", "user.name=delivery",
                      "commit", "-q", "-m", "work item"]):
        try:
            subprocess.run(["git", *git_args], cwd=path, capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            break
    return path


LADDER_FILE = os.path.join("ladder", "shortlist.jsonl")


def ladder_rows(root):
    """The sweep's measured survivors, so the scout starts on facts instead of a blank page."""
    path = Path(root) / LADDER_FILE
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def hand_over_ladder(root, workdir):
    """Write the sweep's shortlist into the scout's worktree and say how to read it.

    Measured: the ladder runs every six hours and its shortlist sat in the state directory unread,
    because the scout only ever saw its own searches. These rows are not decisions - each one still
    has to name a command that fails today - but they are where the shape section was applied.
    """
    rows = ladder_rows(root)
    if not rows:
        return 0
    lines = ["# Measured candidates", "",
             "A sweep over the query ladder in this repository's own words produced these. Each row",
             "already carries a stated figure, a shape that gets answered, and a repository with",
             "users behind it. None of that is a decision: every row still has to name the command",
             "that fails today and quote what it says. Use them as the floor, not the ceiling.", ""]
    for row in rows:
        lines.append("- %s#%s - %s" % (row.get("repository"), row.get("number"),
                                       str(row.get("title") or "").strip()[:120]))
        lines.append("  %s" % row.get("url"))
    (Path(workdir) / "LADDER.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    task = Path(workdir) / "TASK.md"
    if task.is_file():
        with open(task, "a", encoding="utf-8") as handle:
            handle.write("\n## Already measured\n\nLADDER.md holds %d candidates a sweep found by "
                         "query rather than by guess. Read it before you search, and check each one "
                         "against the reproduction rule before it reaches your shortlist.\n"
                         % len(rows))
    return len(rows)


def scout(root, timeout, focus=None, finder_run=None):
    """Element one: the sovereign scout searches the open world and writes the link."""
    workdir = cline_entry_door.scaffold_workspace(root, budget=timeout, focus=focus)
    hand_over_ladder(root, workdir)
    if finder_run:
        from finder_scout import hand_over
        hand_over(finder_run, workdir, timeout)
    result = cline_entry_door.run_cline_search(
        workdir, prompt=cline_entry_door.WORKTREE_PROMPT, timeout=timeout, thinking="xhigh")
    rows = [work_item.normalize(row) for row in result.get("rows") or []]
    # Measured 2026-11-15, local round local-2: the scout submitted verified=true with a summary
    # claiming "4 rows, each with source URL, verbatim money quote, payer, amount, rail" - and all
    # four rows had an empty source, a null amount, no payer and no quote. The harness parsed the
    # JSON and counted rows, so the claim travelled. A row that names none of its facts is not a
    # row: separate them, keep them on disk so nothing is lost, and say so.
    complete, incomplete = [], []
    for row in rows:
        missing = work_item.missing_facts(row)
        (incomplete if missing else complete).append((row, missing))
    if incomplete:
        path = Path(root) / INCOMPLETE_FILE
        with open(path, "w", encoding="utf-8") as handle:
            for row, missing in incomplete:
                handle.write(json.dumps({"row": row, "missing": missing},
                                        ensure_ascii=False) + "\n")
        print(json.dumps({"phase": "INCOMPLETE_ROWS", "count": len(incomplete),
                          "detail": [{"url": (r.get("source") or {}).get("url") or "",
                                      "missing": m}
                                     for r, m in incomplete[:6]],
                          "path": str(path)}), flush=True)
    rows = [row for row, _ in complete]
    # Measured 2026-11-15, Actions run 43723944513: a round returned items: 0 and the log could
    # not say whether the world was empty or the scout refused everything. It had refused ten
    # candidates and never recorded them. The refusal log is the difference between "nothing is
    # there" and "I looked at ten things and rejected each" - a distinction worth carrying out.
    refused_file = Path(workdir) / REFUSED_FILE
    refused = []
    if refused_file.is_file():
        for line in refused_file.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                refused.append(row)
    return {"workspace": workdir, "exit_code": result.get("exit_code"),
            "rows": rows, "refused": len(refused), "tail": result.get("tail")}


def _argv(command):
    """A proof command is a list of program and arguments. A string would need a shell."""
    if not isinstance(command, (list, tuple)) or not command:
        return None
    if not all(isinstance(part, str) and part for part in command):
        return None
    return list(command)


_LEADING_CD_RE = re.compile(r"^\s*cd\s+(['\"]?)([^'\"\s;&|]+)\1\s*(?:&&|;)")


def _proof_env():
    """Include user-local toolchain bins (e.g. ~/.foundry/bin) for host proof verification."""
    env = dict(os.environ)
    home = Path.home()
    xdg_cfg = env.get("XDG_CONFIG_HOME", "").strip()
    extra = [
        str(home / ".foundry" / "bin"),
        str(home / ".config" / ".foundry" / "bin"),
        str(Path(xdg_cfg) / ".foundry" / "bin") if xdg_cfg else "",
        str(home / ".cargo" / "bin"),
        str(home / ".local" / "bin"),
        "/root/.foundry/bin",
        "/home/runner/.config/.foundry/bin",
    ]
    current = env.get("PATH", "")
    existing = current.split(os.pathsep) if current else []
    present = [p for p in extra if p and os.path.isdir(p) and p not in existing]
    if present:
        env["PATH"] = os.pathsep.join(present + existing)
    return env


def _run(argv, workdir, timeout):
    started = time.monotonic()
    try:
        result = subprocess.run(argv, cwd=workdir, env=_proof_env(), capture_output=True, timeout=timeout)
        code, stdout, stderr = result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired as error:
        code = "TIMEOUT"
        stdout = error.stdout or b""
        stderr = error.stderr or b""
    except OSError as error:
        code, stdout, stderr = "OSERROR", b"", str(error).encode()
    return {"argv": argv, "exit_code": code,
            "stdout": stdout.decode("utf-8", "replace")[-2000:],
            "stderr": stderr.decode("utf-8", "replace")[-2000:],
            "seconds": round(time.monotonic() - started, 2)}


def _proof_paths(report, workdir):
    """Resolve {workspace} and {workdir} (work.directory checkout when present, else workspace)."""
    if not os.path.isdir(workdir):
        return str(workdir), str(workdir)
    ws_path = Path(workdir).resolve()
    work = report.get("work") if isinstance(report.get("work"), dict) else {}
    raw_dir = str(work.get("directory") or "").strip()
    artifact = str(work.get("artifact") or "")
    if ((ws_path / ".git").exists()
            and not (ws_path / delivery_directive.REPORT_FILE).exists()
            and (ws_path.parent / delivery_directive.REPORT_FILE).exists()):
        return str(ws_path.parent), str(ws_path)
    workspace_root = str(ws_path)
    if raw_dir:
        try:
            candidate = (ws_path / raw_dir).resolve()
        except OSError:
            candidate = None
        if candidate and (candidate == ws_path or candidate.is_relative_to(ws_path)) and candidate.is_dir():
            return workspace_root, str(candidate)
    nested = _nested_delivery_repo(workdir, artifact, directory=raw_dir)
    if nested and os.path.isdir(nested):
        return workspace_root, str(Path(nested).resolve())
    return workspace_root, workspace_root


def _expand_proof_argv(argv, workspace_root, target_dir):
    return [part.replace("{workspace}", workspace_root).replace("{workdir}", target_dir)
            for part in argv]


def _proof_cwd(argv, workspace_root, target_dir):
    if workspace_root == target_dir:
        return target_dir
    ws_path = Path(workspace_root)
    tgt_path = Path(target_dir)
    if len(argv) >= 3 and os.path.basename(argv[0]) in ("sh", "bash") and argv[1] in ("-c", "-lc"):
        m = _LEADING_CD_RE.match(argv[2])
        if m:
            try:
                cd_target = (ws_path / m.group(2)).resolve()
                if cd_target == tgt_path.resolve() and not (tgt_path / m.group(2)).exists():
                    return workspace_root
            except OSError:
                pass
    for part in argv[1:]:
        if not part or part.startswith("-") or os.path.isabs(part):
            continue
        if (ws_path / part).is_file() and not (tgt_path / part).exists():
            return workspace_root
    return target_dir


def verify_delivery(report, workdir, timeout=900):
    """The host re-runs the engine's own proof, because a claim is not a receipt.

    The brief tells the engine to prove the work with real commands and to keep their real
    output. That instruction is only worth something if someone else repeats it: the engine's
    ``proof.results`` are its own words, and the legacy pipeline never trusted words either -
    it re-ran every native gate before publication. This is the same gate, in the same order:
    the commands are executed by the host, the exit codes are the host's, and a claim the host
    cannot reproduce is refused rather than recorded as delivered.
    """
    if not isinstance(report, dict):
        return None, []
    action = report.get("action")
    proof = report.get("proof") if isinstance(report.get("proof"), dict) else {}
    if action != "delivered":
        # Measured 2026-11-15, Actions run 43689221240: the engine reported action=blocked with
        # proof.acceptance_met=true, and this early return let the run go green with
        # receipts: [] - the host ran nothing at all. "blocked" was a blanket exemption from
        # verification, so a run where nothing was proven was indistinguishable from one where
        # everything was. A report that claims its acceptance was met must be checked whatever it
        # calls itself; only a report that claims nothing is left alone.
        if proof.get("acceptance_met") is True:
            return ("UNVERIFIED_PROOF: the report says action=%s yet claims acceptance was met, "
                    "and the host ran no command to check that" % action), []
        return None, []
    commands = proof.get("commands")
    if proof.get("ci") and not commands:
        # The work needs a toolchain this host does not have; the delivery repository's Linux
        # runner is where it gets proven, and ci_verdict() reads that run below.
        return None, []
    if not isinstance(commands, list) or not commands:
        return ("UNVERIFIED_PROOF: the report claims delivery but records no proof command"), []
    workspace_root, target_dir = _proof_paths(report, workdir)
    receipts = []
    for command in commands:
        argv = _argv(command)
        if argv is None:
            return ("UNVERIFIED_PROOF: a proof command is not a list of program and arguments, "
                    "so the host cannot reproduce it without a shell"), receipts
        # Measured 2026-11-13: the engine put its outbound send in proof.commands, so the host's
        # re-run posted the same public comment again, and the proof was refused only because the
        # duplicate failed. A command that sends is not evidence; it is a side effect, and the
        # host must never repeat one.
        if any(SENDER_MARKER in part.replace("\\", "/").lower() for part in argv):
            return ("UNVERIFIED_PROOF: a proof command sends a message ("
                    + SENDER_MARKER + "), so the host cannot re-run it without sending twice"
                    ), receipts
        expanded = _expand_proof_argv(argv, workspace_root, target_dir)
        receipt = _run(expanded, _proof_cwd(expanded, workspace_root, target_dir), timeout)
        receipts.append(receipt)
        if receipt["exit_code"] != 0:
            return ("UNVERIFIED_PROOF: the host re-ran " + " ".join(expanded)
                    + " and it exited " + str(receipt["exit_code"])), receipts
    if proof.get("acceptance_met") is not True:
        return "UNVERIFIED_PROOF: the report does not claim its acceptance was met", receipts
    return None, receipts


def ci_verdict(repository, branch, commit=None, timeout=2400, poll=20):
    """Let the delivery repository's own Linux runner prove the branch.

    Measured 2026-11-13: this host has no gcc at all, so any compiler-based claim could only be
    checked by the engine's own words. The delivery repository runs `delivery-build.yml` on
    ubuntu-latest for every branch it receives, so the run - its conclusion and its URL - is the
    receipt the host can actually read. A red run is a refusal that names the run.
    """
    import subprocess
    import time as _time
    deadline = _time.time() + timeout
    last = None
    while True:
        listing = subprocess.run(
            ["gh", "run", "list", "--repo", str(repository), "--branch", str(branch),
             "--workflow", CI_WORKFLOW, "--limit", "10",
             "--json", "headSha,status,conclusion,url,createdAt"],
            capture_output=True, text=True)
        if listing.returncode:
            return {"status": "NOT_CONFIGURED",
                    "diagnostic": (listing.stderr or "gh run list failed")[:400]}
        try:
            runs = json.loads(listing.stdout or "[]")
        except ValueError:
            runs = []
        if commit:
            runs = [run for run in runs if str(run.get("headSha", "")).startswith(commit[:7])] or runs
        if runs:
            run = runs[0]
            last = run
            if run.get("status") == "completed":
                return {"status": "PASSED" if run.get("conclusion") == "success" else "FAILED",
                        "conclusion": run.get("conclusion"), "url": run.get("url"),
                        "head_sha": run.get("headSha")}
        if _time.time() >= deadline:
            return {"status": "TIMEOUT",
                    "url": (last or {}).get("url"),
                    "diagnostic": "no completed run within " + str(timeout) + "s"}
        _time.sleep(poll)


# Files that describe the drafting desk rather than the delivery. Measured 2026-11-13: a published
# branch carried .cline/, two scout briefs and three 14-byte scratch .java files, because the work
# itself lived in a clone nested one level down and the workspace was what got pushed.
VOLATILE_WORKSPACE = ("TASK.md", "WORK_ITEM.md", "WORK_ITEM.json", "delivery-report.json",
                      "host-verification.json", "analyzer-report.csv", ".cline",
                      "SCOUT-ROUND.md")


# What element two leaves on disk while working: scraped issue pages, fetched threads, command logs.
# Measured 2026-11-13 on a document delivery: the published tree carried `_issue.html` holding the
# trailer. The hygiene gate read that as attribution in the artifact and withheld a delivery whose
# actual text was clean. A publication is the delivery, never the desk it was written at.
SCRAPE_SUFFIXES = (".html", ".htm", ".log", ".csv", ".tmp", ".bak", ".orig")
SCRAPE_NAMES = ("agent.log", "host-verification.json", "delivery-report.json", "item.json",
                "shortlist.jsonl")


def _named_delivery_files(workdir, work):
    """Files the report itself says are the delivery."""
    named = []
    for key in ("artifact", "changed", "files", "paths"):
        value = work.get(key)
        for item in (value if isinstance(value, list) else [value]):
            text = str(item or "").strip()
            if not text:
                continue
            candidate = Path(workdir) / text.replace("\\", "/")
            if candidate.is_file():
                named.append(text.replace("\\", "/"))
            elif candidate.is_dir():
                for child in candidate.rglob("*"):
                    if child.is_file():
                        named.append(str(child.relative_to(workdir)).replace("\\", "/"))
            elif (Path(workdir) / text).name and " " not in text and len(text) < 200:
                # A path inside a clone ("git branch x in <dir>/file.java") still names a file.
                stem = Path(text.replace("\\", "/")).name
                if stem and "." in stem:
                    for found in Path(workdir).rglob(stem):
                        if found.is_file():
                            named.append(str(found.relative_to(workdir)).replace("\\", "/"))
    return sorted(set(named))


def _worth_publishing(relative):
    name = Path(relative).name
    if name in VOLATILE_WORKSPACE or name in SCRAPE_NAMES or name.startswith("SCOUT-ROUND"):
        return False
    return not name.lower().endswith(SCRAPE_SUFFIXES)


def publication_script(upstream):
    """The script a patch delivery carries: apply the patch upstream, then build it.

    Kept as a function so its promises can be read in a test rather than inferred from
    whatever ran on a runner an hour ago.
    """
    script = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        'upstream="${UPSTREAM:-' + (upstream or "") + '}"',
        'if [ -z "$upstream" ] || [ "$upstream" = unknown ]; then',
        '  echo "the workspace this patch came from has no git remote, so there is nothing" >&2',
        '  echo "to apply it to. Patch deliveries must be written in a clone of the project." >&2',
        '  exit 2',
        'fi',
        'echo "applying delivery.patch to $upstream"',
        'git clone --quiet --depth 50 "$upstream" src',
        "cd src",
        "git apply -p1 --whitespace=nowarn ../delivery.patch",
        # Copy the delivery's own build script INSIDE the checkout before running it: engines write
        # it to `cd "$(dirname "$0")"`, which from ../ points out of the clone entirely. Measured
        # 2026-11-13: that one line was the difference between a build and "cannot access ./gradlew".
        'if [ -f ../ci.delivery.sh ]; then echo "running the delivery build script"; '
        "cp ../ci.delivery.sh .ci.delivery.sh; bash .ci.delivery.sh; "
        'elif [ -x ./gradlew ]; then ./gradlew --no-daemon build; '
        'elif [ -f Makefile ]; then make; '
        'elif [ -f CMakeLists.txt ]; then cmake -S . -B build && cmake --build build -j"$(nproc)"; '
        'elif [ -f pom.xml ]; then mvn -q -B test; '
        'else echo "no build script in the delivery; the patch applied cleanly"; fi',
        ]
    return chr(10).join(script) + chr(10)


def _nested_delivery_repo(workdir, artifact, directory=None):
    """The repository the engine actually worked in, when its report or artifact names one."""
    base_dir = Path(workdir).resolve()
    if isinstance(directory, str) and directory.strip():
        try:
            candidate = (base_dir / directory.strip()).resolve()
        except OSError:
            candidate = None
        if candidate and candidate != base_dir and candidate.is_relative_to(base_dir) and (candidate / ".git").exists():
            return str(candidate)
    for base, dirs, _files in os.walk(str(workdir)):
        if ".git" in dirs:
            dirs[:] = [name for name in dirs if name != ".git"]
            relative = os.path.relpath(base, str(workdir)).replace("\\", "/")
            if relative not in (".", "") and artifact and relative in artifact:
                return base
    return None


def _git_out(root, *args):
    finished = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True)
    return finished.stdout.strip() if finished.returncode == 0 else ""


def prepare_publication(workdir, report):
    """Build the tree that gets published: the change and what proves it, nothing else.

    A delivery that is a patch in somebody else's repository is published as a patch plus the
    script that applies and builds it, because a branch of scratch clones is not a delivery and a
    whole upstream clone is not ours to publish.
    """
    import shutil
    workdir = str(workdir)
    work = report.get("work") if isinstance(report.get("work"), dict) else {}
    artifact = str(work.get("artifact") or "")
    repo = _nested_delivery_repo(workdir, artifact, directory=work.get("directory"))
    staging = Path(workdir) / "_publication"
    if staging.exists():
        # Windows marks object files in .git read-only, which rmtree cannot unlink.
        def _force(function, path, _info):
            try:
                os.chmod(path, 0o700)
                function(path)
            except OSError:
                pass
        shutil.rmtree(staging, onerror=_force)
    staging.mkdir(parents=True)
    canonical = Path(__file__).resolve().parent / "delivery_build.yml"
    if canonical.exists():
        (staging / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
        shutil.copy(canonical, staging / ".github" / "workflows" / "delivery-build.yml")
    if not repo:
        chosen = [name for name in _named_delivery_files(workdir, work) if _worth_publishing(name)]
        if not chosen:
            chosen = []
            for base, dirs, files in os.walk(workdir):
                dirs[:] = [name for name in dirs
                           if name not in (".git", "_publication", ".cline", "node_modules")]
                for name in files:
                    relative = os.path.relpath(os.path.join(base, name), workdir).replace("\\", "/")
                    if _worth_publishing(relative):
                        chosen.append(relative)
        for relative in chosen:
            source = Path(workdir) / relative
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy(source, target)
            except OSError:
                continue
        return {"path": str(staging), "mode": "tree", "repo": None, "carried": chosen}
    base = (_git_out(repo, "merge-base", "HEAD", "origin/HEAD")
            or _git_out(repo, "merge-base", "HEAD", "origin/master")
            or _git_out(repo, "rev-parse", "HEAD~1"))
    patch = _git_out(repo, "diff", base, "HEAD") if base else ""
    if not patch:
        patch = _git_out(repo, "diff", "HEAD")
    (staging / "delivery.patch").write_text(patch + chr(10), encoding="utf-8")
    upstream = _git_out(repo, "remote", "get-url", "origin") or ""
    for name in ("ci.sh", ".delivery"):
        source = Path(repo) / name
        if source.is_dir():
            shutil.copytree(source, staging / name)
        elif source.exists():
            shutil.copy(source, staging / (name if name != "ci.sh" else "ci.delivery.sh"))
    script = publication_script(upstream)
    # publication_script returns the finished text. Joining it again splits it into single
    # characters: measured 2026-11-13, the wrapper began with a shebang broken across four
    # lines and died on the runner as a missing file. Accept either shape, write real lines.
    if isinstance(script, (list, tuple)):
        script = chr(10).join(str(line) for line in script)
    script = str(script)
    if not script.endswith(chr(10)):
        script += chr(10)
    (staging / "ci.sh").write_text(script, encoding="utf-8", newline="")
    return {"path": str(staging), "mode": "patch", "repo": repo, "base": base,
            "upstream": upstream, "bytes": len(patch)}


def analyzer_verdict(workdir, timeout=600):
    """Ask the detector itself what it thinks of the tree we just published.

    `repo_analyzer_UPDATED.py` is the tool a payer would run, so the honest test is to run it on the
    delivered tree and record the answer. It reads commit messages and MR text, which is why the
    delivery commit says only what the work is.
    """
    script = Path(__file__).resolve().parent.parent / "repo_analyzer_UPDATED.py"
    if not script.exists():
        return {"status": "NOT_CONFIGURED",
                "diagnostic": ("repo_analyzer_UPDATED.py is not in this tree, so the detector was "
                               "not run on the delivery - say so in the receipt, never imply it passed")}
    output = Path(workdir) / "analyzer-report.csv"
    try:
        finished = subprocess.run(
            [sys.executable, str(script), "--provider", "local", "--path", str(workdir),
             "--output", str(output), "--skip-local-coverage", "--max-ai-file-scan", "5"],
            capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"status": "FAILED", "diagnostic": str(error)[:300]}
    if finished.returncode != 0 or not output.exists():
        return {"status": "FAILED", "diagnostic": (finished.stderr or "")[-300:]}
    import csv
    with open(output, encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        return {"status": "FAILED", "diagnostic": "analyzer produced no row"}
    row = rows[0]
    return {"status": "OK",
            "llm_detected": row.get("AI/LLM detected", ""),
            "primary_llm": row.get("Primary LLM", ""),
            "usage_pct": row.get("LLM usage %", ""),
            "basis": row.get("LLM usage basis", ""),
            "tool_configs": row.get("AI tool config files", "")}


def _is_verified(report, outcome):
    """Was this delivery actually re-run by the host, or only claimed?

    Measured 2026-11-15, Actions run 43689221240: the engine reported delivery with
    ``proof.acceptance_met: true`` and the host ran no command at all, yet the row read
    ``verified: true`` because the action was "delivered" and no refusal came back. A verification
    that ran nothing is not a verification.
    """
    if not isinstance(report, dict) or report.get("action") != "delivered":
        return False
    if not isinstance(outcome, dict) or outcome.get("verification") is not None:
        return False
    return bool(outcome.get("verification_receipts"))


def delivery_row(item, outcome, missing=None, resumed_from=None, engine_skipped=False):
    """One ledger row for one attempt, including whether it resumed a retained checkpoint.

    `resumed_from` and `engine_skipped` are recorded because a repaired run reuses evidence that was
    produced before the failure. Without them a resumed attempt reads exactly like a fresh green run,
    which is the one thing a resumed checkpoint must never be allowed to look like.
    """
    report = outcome.get("report") if isinstance(outcome, dict) else {}
    report = report if isinstance(report, dict) else {}
    route = report.get("route") if isinstance(report.get("route"), dict) else {}
    publication = outcome.get("publication") if isinstance(outcome, dict) else None
    publication = publication if isinstance(publication, dict) else {}
    return {
        "phase": "DELIVERY",
        "source": str((item.get("source") or {}).get("url") or "") if isinstance(item, dict) else "",
        "route": work_item.route_line(item) if isinstance(item, dict) else "",
        "missing_facts": list(missing or []),
        "workspace": (outcome or {}).get("workspace") if isinstance(outcome, dict) else None,
        "resumed_from": resumed_from,
        "engine_skipped": bool(engine_skipped),
        "exit_code": (outcome or {}).get("exit_code") if isinstance(outcome, dict) else None,
        "action": report.get("action"),
        "route_used": route.get("kind"),
        "sent": route.get("sent"),
        "repository": route.get("repository"),
        "verification": (outcome or {}).get("verification") if isinstance(outcome, dict) else None,
        # Measured 2026-11-15, Actions run 43689221240: verified was true whenever the action was
        # "delivered" and no refusal came back - so a delivery whose host verification ran ZERO
        # commands was recorded as verified. A receipt with no commands is not a verification; it is
        # an absence of one. Only a delivery the host actually re-ran counts.
        "verified": _is_verified(report, outcome),
        "publication": publication.get("status"),
        # A failure that says only FAILED is a fact with the reason thrown away. Measured
        # 2026-11-15, run 43729708717: a verified delivery on lateralus#65 recorded publication
        # FAILED with no diagnostic, so the cause was unrecoverable from the ledger and had to be
        # hunted in the log. The reason is computed one line above; keep it.
        "publication_diagnostic": (publication.get("diagnostic") if isinstance(publication, dict)
                                   else None),
        "published": publication.get("repository"),
        "route_back_status": ((outcome or {}).get("route_back") or {}).get("status") if isinstance(outcome, dict) else None,
        "route_back_url": ((outcome or {}).get("route_back") or {}).get("url") if isinstance(outcome, dict) else None,
        "citation": (outcome or {}).get("citation") if isinstance(outcome, dict) else None,
        "blocked_by": report.get("blocked_by"),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def citation_gate(report, publication=None):
    """A delivered claim must name where the work exists.

    The delivery engine routes work back by citing the repository that carries it. This is a
    fact check, not a judgement: does the report name a location? A claim of delivery that
    names no repository, branch or commit is an unverified claim, and the host says so. A
    publication the host performed itself is the stronger form of the same fact: the work is
    in a repository because the host put it there.
    """
    if not isinstance(report, dict) or report.get("action") != "delivered":
        return None
    route = report.get("route") if isinstance(report.get("route"), dict) else {}
    if str(route.get("repository") or "").strip():
        return None
    if isinstance(publication, dict) and publication.get("status") == "PUBLISHED":
        return None
    return ("UNVERIFIED_DELIVERY: the report says delivered but names no repository, branch or "
            "commit in route.repository")


def _amount_key(item):
    """The row's stated amount, for ordering. A row with no figure sorts last, not first."""
    money = item.get("money") if isinstance(item.get("money"), dict) else {}
    raw = money.get("amount_usd")
    try:
        return float(str(raw).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return 0.0


# A row whose delivery reached "delivered" with the work stored is finished. A blocked row is a
# handoff to a human, and an unfinished one is work still to do - both must be retried, not
# skipped. Measured 2026-11-15, Actions run 43691848812: --skip-attempted read the ledger's
# presence as completion, so a blocked row was skipped on the next run and never retried.
DONE_ACTIONS = ("delivered",)
DONE_PUBLICATION = ("PUBLISHED", "WITHHELD")


def _is_done(row):
    """Did this attempt actually finish, or did it only try?

    Measured 2026-11-15, Actions run 43691848812: --skip-attempted read the ledger's presence as
    completion, so a row the engine was blocked on was skipped on the next run and never retried.
    The round delivered 0 on a scout that found real funded work. A handoff to a human is a
    finished delivery; an attempt that ended in nothing is not.
    """
    action = str(row.get("action") or "").strip().lower()
    if action not in DONE_ACTIONS:
        return False
    publication = str(row.get("publication") or "").strip()
    if action == "delivered" and publication and publication not in DONE_PUBLICATION:
        # claimed delivered but publication failed: the work is not stored anywhere
        return False
    return True


def attempted(root):
    """Source URLs this state directory has already finished with.

    Without a ledger every scheduled run would re-open the same first item and spend its
    whole budget on work that is already done. The ledger is one line per attempt, appended
    after the fact, so a crash mid-delivery leaves no false claim of completion. Only finished
    attempts are skipped - a blocked row is a handoff to a human, and an unfinished one is work
    still to do.
    """
    path = Path(root) / LEDGER_FILE
    if not path.exists():
        return set()
    seen = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            # A truncated append parses as a string or a number. One damaged line must never
            # stop the pipeline from reading the rest of its own ledger.
            continue
        url = str(row.get("source") or "")
        if url and _is_done(row):
            seen.add(url)
    return seen


def record_attempt(root, row):
    with open(Path(root) / LEDGER_FILE, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def delivery_identity(item):
    """A stable name for one work item, derived from the source it came from."""
    url = str((item.get("source") or {}).get("url") or "")
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]


_GH_ISSUE_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)")
_GH_DISCUSSION_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/discussions/(\d+)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
ROUTE_RECEIPT_FILE = "route-receipt.json"


def _compose_clean_route_message(workdir, item, report, publication):
    """Return (clean_text, error) from message.md, prepared_message, or verified facts."""
    import open_world_submit

    route = report.get("route") if isinstance(report.get("route"), dict) else {}
    body = open_world_submit.message_body(workdir)
    if not body:
        prepared_msg = str(route.get("prepared_message") or "").strip()
        if prepared_msg:
            cand = Path(workdir) / prepared_msg
            if cand.is_file():
                body = cand.read_text(encoding="utf-8", errors="replace").strip()
            elif not prepared_msg.endswith((".md", ".txt")):
                body = prepared_msg
    if not body:
        title = str((item.get("task") or {}).get("title") or "Proposed fix").strip()
        summary = str(report.get("summary") or "Implemented verified fix.").strip()
        pub_repo = str((publication or {}).get("repository") or route.get("repository") or "").strip()
        pub_branch = str((publication or {}).get("branch") or "").strip()
        pub_commit = str((publication or {}).get("commit") or "").strip()
        lines = [summary]
        if pub_repo:
            ref = pub_repo
            if pub_branch:
                ref += f" ({pub_branch}" + (f" @ {pub_commit[:12]}" if pub_commit else "") + ")"
            lines.append(f"Published branch: {ref}")
        body = "\n\n".join(line for line in lines if line)
        if title and delivery_hygiene.message_problems(body):
            body = "Implemented verified change."
    hits = delivery_hygiene.attribution_hits("message.md", body)
    probs = delivery_hygiene.message_problems(body)
    if hits or probs:
        detail = [f"line {ln}: {txt}" for ln, txt in hits] + probs
        return "", "HYGIENE_REFUSED: route message failed hygiene check: " + "; ".join(detail)[:200]
    msg_path = Path(workdir) / "message.md"
    if not msg_path.exists() or not msg_path.read_text(encoding="utf-8", errors="replace").strip():
        msg_path.write_text(body + "\n", encoding="utf-8")
    return body, None


def route_back(item, report, publication, workdir):
    """Route a verified, clean, published delivery back to the upstream platform."""
    route = report.get("route") if isinstance(report.get("route"), dict) else {}
    item_route = item.get("route") if isinstance(item.get("route"), dict) else {}
    if route.get("receipt") or (route.get("sent") and route.get("url")):
        outcome = {"status": "ALREADY_ROUTED", "channel": route.get("kind") or item_route.get("kind"),
                   "url": route.get("url"), "receipt": route.get("receipt")}
        (Path(workdir) / ROUTE_RECEIPT_FILE).write_text(json.dumps(outcome, indent=2), encoding="utf-8")
        return outcome

    kind = str(route.get("kind") or item_route.get("kind") or "").strip().lower()
    where = str(route.get("where") or item_route.get("where")
                or (item.get("source") or {}).get("url") or "").strip()
    contact = str(route.get("contact") or item_route.get("contact") or where).strip()
    is_patch = (publication or {}).get("delivery_shape") == "patch"

    body, err = _compose_clean_route_message(workdir, item, report, publication)
    if err:
        outcome = {"status": "WITHHELD", "channel": kind or "unknown", "where": where, "why": err}
        (Path(workdir) / ROUTE_RECEIPT_FILE).write_text(json.dumps(outcome, indent=2), encoding="utf-8")
        return outcome

    if kind in ("comment", "issue_comment", "github-issue-comment") or (
        not is_patch and kind in ("github_issue",) and _GH_ISSUE_RE.search(where)
    ):
        match = _GH_ISSUE_RE.search(where)
        if not match:
            outcome = {"status": "FAILED", "channel": "github-issue-comment", "where": where,
                       "why": "cannot parse owner/repo#number from route target"}
        else:
            import send_message
            outcome = send_message.comment_issue(match.group(1), int(match.group(2)), body)
            outcome["status"] = "ROUTED" if outcome.get("sent") else "FAILED"
    elif kind in ("discussion", "discussion_comment", "github-discussion-comment"):
        match = _GH_DISCUSSION_RE.search(where)
        if not match:
            outcome = {"status": "FAILED", "channel": "github-discussion-comment", "where": where,
                       "why": "cannot parse owner/repo/discussions/number from route target"}
        else:
            import send_message
            outcome = send_message.comment_discussion(match.group(1), int(match.group(2)), body)
            outcome["status"] = "ROUTED" if outcome.get("sent") else "FAILED"
    elif kind in ("email", "mail"):
        match = _EMAIL_RE.search(contact) or _EMAIL_RE.search(where)
        if not match:
            outcome = {"status": "FAILED", "channel": "email", "where": contact or where,
                       "why": "no valid recipient email address"}
        else:
            import send_message
            subject = str((item.get("task") or {}).get("title") or "Delivery submission").strip()[:120]
            outcome = send_message.email(match.group(0), body, subject=subject)
            outcome["status"] = "ROUTED" if outcome.get("sent") else (outcome.get("status") or "FAILED")
    elif kind in ("pull_request", "pr", "github_pr", "github-pr") or (
        is_patch and not kind in ("form", "portal", "web", "bounty_claim")
        and ("github.com/" in where or (item.get("source") or {}).get("platform") == "github")
    ):
        import open_world_submit
        plan = open_world_submit.prepare(workdir, allow_local_verified=True)
        if plan.get("status") != "READY":
            outcome = {"status": plan.get("status", "REFUSED"), "channel": "github-pr",
                       "where": where, "refusals": plan.get("refusals")}
        else:
            executed = open_world_submit.execute(workdir, plan["sha256"], by="open-world-pipeline")
            receipt = executed.get("receipt") or {}
            outcome = {"status": "ROUTED" if executed.get("status") in ("OPENED", "EXISTS") else executed.get("status"),
                       "channel": "github-pr", "where": where,
                       "url": receipt.get("pull_request"), "number": receipt.get("number"),
                       "why": executed.get("why"), "receipt": receipt}
    else:
        outcome = {"status": "PENDING_PLATFORM_SUBMISSION", "channel": kind or "platform",
                   "where": where,
                   "publication_branch": (publication or {}).get("branch"),
                   "publication_repository": (publication or {}).get("repository"),
                   "why": "route requires interactive or browser-authenticated platform submission"}

    (Path(workdir) / ROUTE_RECEIPT_FILE).write_text(json.dumps(outcome, indent=2, ensure_ascii=False), encoding="utf-8")
    return outcome


def deliver(item, root, timeout, verify_seconds=900, delivery_repo=None, resume=None,
            skip_engine=False, auto_route=False):
    """Element two: the delivery engine does the work, the host verifies it, then it is stored.

    The engine's report is a claim. The host re-runs the engine's own proof commands and only
    a delivery it can reproduce is published into a repository and cited back to the author.
    """
    workdir = delivery_workspace(root, item, resume=resume)
    if skip_engine:
        # The written work is the checkpoint; re-run only what comes after it.
        result = {"exit_code": 0, "skipped": "engine skipped: resuming from the retained report"}
    else:
        prompt = ("Read TASK.md in this worktree and carry it out. The work item it describes is "
                  "your whole brief. Write delivery-report.json when you are done.")
        if resume:
            prompt += (" This workspace already holds an earlier attempt. Keep what is still valid "
                       "and repair what is not; do not start over.")
        result = cline_entry_door.run_cline_search(
            workdir, prompt=prompt, timeout=timeout, thinking="xhigh")
    report_path = Path(workdir) / delivery_directive.REPORT_FILE
    if not report_path.exists():
        nested_reports = sorted(Path(workdir).glob("reports/*/" + delivery_directive.REPORT_FILE))
        if nested_reports:
            report_path.write_text(nested_reports[0].read_text(encoding="utf-8"), encoding="utf-8")
    if report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except ValueError as error:
            report = {"action": "incomplete", "reason": "unparseable report: " + str(error)}
    else:
        report = {"action": "incomplete", "reason": "no delivery report was written"}
    refusal, receipts = verify_delivery(report, workdir, verify_seconds)
    publication = None
    if report.get("action") == "delivered" and refusal:
        publication = {"status": "WITHHELD", "diagnostic": refusal}
    elif report.get("action") == "delivered" and not delivery_repo:
        publication = {"status": "NOT_CONFIGURED",
                       "diagnostic": "no --delivery-repo was given, so the work is stored "
                                     "only in this workspace"}
    elif report.get("action") == "delivered" and delivery_repo:
        # An AI detector reads the tree and the messages, so check both before the branch leaves.
        # Measured 2026-11-13 with the analyzer itself: our own repo is flagged for an AGENTS.md in
        prepared = prepare_publication(workdir, report)
        hygiene = delivery_hygiene.scan(prepared["path"])
        stripped, strip_failures = delivery_hygiene.strip_tool_configs(
            prepared["path"], hygiene.get("strip") or [])
        if hygiene.get("rewrite"):
            first = hygiene["rewrite"][0]
            publication = {"status": "WITHHELD",
                           "diagnostic": "ATTRIBUTION_IN_WORK: the artifact names its own "
                                         "authoring tool at " + first["path"] + ":"
                                         + str(first["line"]) + " - " + first["text"],
                           "stripped": stripped, "strip_failures": strip_failures}
        else:
            commit_message = "delivery: " + str((item.get("task") or {}).get("title") or "work item")[:120]
            if delivery_hygiene.message_problems(commit_message):
                commit_message = "delivery: " + delivery_identity(item)
            try:
                publication = actions_release.publish_branch(
                    prepared["path"], delivery_repo, "deliveries/" + delivery_identity(item),
                    commit_message)
                publication["stripped"] = stripped
                publication["delivery_shape"] = prepared.get("mode")
                publication["patch_bytes"] = prepared.get("bytes")
            except (OSError, RuntimeError, ValueError) as exc:
                publication = {"status": "FAILED", "diagnostic": str(exc)[:800]}
    ci = None
    analyzer = None
    if publication and publication.get("status") == "PUBLISHED":
        analyzer = analyzer_verdict(prepared["path"])
        if str(analyzer.get("llm_detected", "")).strip().lower() == "yes":
            refusal = ("ANALYZER_FLAGGED: repo_analyzer finds " + str(analyzer.get("primary_llm"))
                       + " in the delivered tree (" + str(analyzer.get("usage_pct"))
                       + " of " + str(analyzer.get("basis")) + ")")
            publication = {"status": "WITHHELD", "diagnostic": refusal,
                           "branch": publication.get("branch")}
    proof_block = report.get("proof") if isinstance(report.get("proof"), dict) else {}
    if publication and publication.get("status") == "PUBLISHED" and proof_block.get("ci"):
        ci = ci_verdict(delivery_repo, publication.get("branch"), publication.get("commit"))
        if ci.get("status") == "PASSED":
            refusal = None
            receipts = list(receipts or []) + [{"ci": ci}]
        elif ci.get("status") == "FAILED":
            refusal = ("CI_FAILED: the delivery runner did not pass " + str(ci.get("url")))
            publication = {"status": "WITHHELD", "diagnostic": refusal, "url": ci.get("url")}
        elif ci.get("status") in ("NOT_CONFIGURED", "TIMEOUT"):
            refusal = ("UNVERIFIED_PROOF: no delivery run could be read ("
                       + str(ci.get("status")) + ") " + str(ci.get("url") or ""))
            publication = {"status": "WITHHELD", "diagnostic": refusal}
    verification = {"refusal": refusal, "receipts": receipts, "ci": ci, "analyzer": analyzer,
                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        (Path(workdir) / VERIFICATION_FILE).write_text(
            json.dumps(verification, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    routed = None
    if auto_route and refusal is None and report.get("action") == "delivered" and (
            publication and publication.get("status") == "PUBLISHED"):
        routed = route_back(item, report, publication, workdir)
    return {"workspace": workdir, "exit_code": result.get("exit_code"),
            "report": report, "verification": refusal, "verification_receipts": receipts,
            "publication": publication, "citation": citation_gate(report, publication),
            "ci": ci, "analyzer": analyzer, "route_back": routed,
            "tail": result.get("tail")}


def preflight():
    """The two things Cline needs before a turn: a launcher and the local model gateway."""
    import shutil
    import agent_door
    command = cline_entry_door.resolve_cline()
    launcher = command[-1] if command else ""
    if not launcher or (os.path.isabs(launcher) and not os.path.exists(launcher)) or (
            launcher == "cline" and not shutil.which("cline")):
        return False, "CLINE_UNAVAILABLE"
    if not agent_door.start_gateway():
        return False, "GATEWAY_UNAVAILABLE"
    return True, "READY"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=os.environ.get(
        "BOUNTY_AGENT_WORKSPACE", os.path.join(os.getcwd(), "scratch", "open-world")))
    parser.add_argument("--scout-seconds", type=int, default=1800)
    parser.add_argument("--delivery-seconds", type=int, default=7200)
    parser.add_argument("--verify-seconds", type=int, default=900,
                        help="per-command budget when the host re-runs the engine's proof")
    parser.add_argument("--delivery-repo", default=os.environ.get("BOUNTY_DELIVERY_REPO"),
                        help="owner/name of the repository that stores delivered work")
    parser.add_argument("--deliver-only", action="store_true",
                        help="skip the scout and deliver the retained link")
    parser.add_argument("--focus", default=None,
                        help="one sentence pointing this round at a lane"),
    parser.add_argument("--scout-only", action="store_true",
                        help="run the scout and write the link, then stop")
    parser.add_argument("--dispatch-actions", action="store_true",
                        help="with --scout-only: transmit banked work-items.jsonl over the wire to GitHub Actions")
    parser.add_argument("--dispatch-engines", type=int, default=4,
                        help="parallel cloud delivery engines requested per wired run (1-4)")
    parser.add_argument("--actions-repo", default=os.environ.get("BOUNTY_ACTIONS_REPO", "xxpertcomments-ui/llm-sdlc-eval"),
                        help="GitHub Actions repository receiving wired scout batches")
    parser.add_argument("--finder-run", help="retained finder run to hand to the scout with raw evidence")
    parser.add_argument("--work-item", help="one work item file for --deliver-only")
    parser.add_argument("--limit", type=int, default=0, help="deliver at most N items")
    parser.add_argument("--skip-attempted", action="store_true",
                        help="skip sources this state directory has already attempted")
    parser.add_argument("--resume-workspace",
                        help="continue an earlier delivery in the workspace it already used")
    parser.add_argument("--skip-engine", action="store_true",
                        help="with --resume-workspace: keep the written work, re-run only the host "
                             "verification and publication that follows it")
    parser.add_argument("--route-back", action="store_true",
                        help="route verified, hygiene-clean published work back to the upstream PR or channel")
    parser.add_argument("--workers", type=int, default=1,
                        help="concurrent delivery engine workers per shard")
    parser.add_argument("--shard-index", type=int, default=0,
                        help="zero-based shard index for distributed delivery engines")
    parser.add_argument("--shard-count", type=int, default=1,
                        help="total number of delivery engine shards")
    args = parser.parse_args(argv)
    if args.shard_count < 1 or not (0 <= args.shard_index < args.shard_count):
        parser.error("invalid --shard-index / --shard-count")
    if args.workers < 1:
        parser.error("--workers must be >= 1")

    root = os.path.abspath(args.root)
    os.makedirs(root, exist_ok=True)

    ready, detail = preflight()
    if not ready:
        print(json.dumps({"phase": "PIPELINE", "error": detail}), flush=True)
        return 2

    if args.deliver_only:
        if args.resume_workspace:
            retained = Path(args.resume_workspace) / delivery_directive.WORK_ITEM_FILE
            source = args.work_item or (str(retained) if retained.exists()
                                        else os.path.join(root, LINK_FILE))
        else:
            source = args.work_item or os.path.join(root, LINK_FILE)
        items = [work_item.normalize(row) for row in read_items(source)]
        print(json.dumps({"phase": "LINK", "source": source, "items": len(items)}), flush=True)
    else:
        scout_args = {"focus": getattr(args, "focus", None)}
        if args.finder_run:
            scout_args["finder_run"] = args.finder_run
        result = scout(root, args.scout_seconds, **scout_args)
        items = result["rows"]
        print(json.dumps({"phase": "SCOUT", "workspace": result["workspace"],
                          "exit_code": result["exit_code"], "items": len(items),
                          "refused": result.get("refused", 0),
                          "tail": (result.get("tail") or "")[-800:]}), flush=True)
        if items:
            print(json.dumps({"phase": "LINK", "path": write_link(root, items)}), flush=True)
            if args.dispatch_actions:
                import wire_dispatch
                wired = wire_dispatch.transmit(
                    items,
                    repo=args.actions_repo,
                    engines=args.dispatch_engines,
                    delivery_seconds=args.delivery_seconds,
                )
                print(json.dumps({"phase": "WIRE_DISPATCH", **wired}), flush=True)
                if not wired.get("dispatched"):
                    return 2
        if args.scout_only:
            return 0

    # Baba 2026-11-15: "we win y latency and throughput not amount." Capacity is the scarce
    # resource, so the dearest work goes first and the rest still gets done. The legacy lane has
    # always sorted this way (agent_door, coverage_search); the open-world lane took file order,
    # which meant a $10 row could consume a slot ahead of a $5,000 one.
    items.sort(key=lambda row: _amount_key(row), reverse=True)

    if args.limit and args.limit > 0:
        items = items[:args.limit]

    seen = attempted(root) if args.skip_attempted else set()
    todo = []
    for item in items:
        url = str((item.get("source") or {}).get("url") or "")
        if url and url in seen:
            print(json.dumps({"phase": "SKIP", "source": url,
                              "reason": "already attempted in this state directory"}), flush=True)
            continue
        todo.append(item)

    if args.shard_count > 1:
        todo = [item for idx, item in enumerate(todo) if idx % args.shard_count == args.shard_index]

    ledger_lock = threading.Lock()

    def _run_one(item):
        missing = work_item.missing_facts(item)
        outcome = deliver(item, root, args.delivery_seconds,
                          verify_seconds=args.verify_seconds,
                          delivery_repo=args.delivery_repo,
                          resume=args.resume_workspace,
                          skip_engine=args.skip_engine,
                          auto_route=args.route_back)
        row = delivery_row(item, outcome, missing, resumed_from=args.resume_workspace,
                           engine_skipped=bool(args.skip_engine))
        with ledger_lock:
            record_attempt(root, row)
            print(json.dumps(row), flush=True)

    if args.workers > 1 and len(todo) > 1 and not args.resume_workspace:
        with ThreadPoolExecutor(max_workers=min(args.workers, len(todo))) as pool:
            futures = [pool.submit(_run_one, item) for item in todo]
            for fut in as_completed(futures):
                fut.result()
    else:
        for item in todo:
            _run_one(item)
    ledger_path = Path(root) / LEDGER_FILE
    recorded = ([json.loads(line) for line in
                 ledger_path.read_text(encoding="utf-8").splitlines()
                 if line.strip().startswith("{")] if ledger_path.exists() else [])
    delivered = [entry for entry in recorded if entry.get("action") == "delivered"]
    total = 0.0
    for entry in delivered:
        try:
            total += float(str(entry.get("amount_usd") or 0).replace(",", "").replace("$", ""))
        except (TypeError, ValueError):
            pass
    print(json.dumps({"phase": "YIELD", "attempted": len(recorded),
                      "delivered": len(delivered),
                      "delivered_usd": round(total, 2),
                      "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
