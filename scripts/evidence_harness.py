"""Prove the fix with the project's own behaviour, before and after.

Maintainers do not merge a patch because a description is convincing; they merge because something
that was broken now works. Measured 2026-11-13 on the rows we admitted: every reviewer ask was for
evidence - "did you test it on a real device", "check out a video for your specific model" - and no
amount of prose answers that. What an agent can produce is narrower and stronger: run the project's
own test, or a reproduction of the reported defect, against the untouched code and against the patch,
and show the first failing and the second passing.

This module runs one command twice in two trees and records what happened. It does not decide that a
patch is correct; it makes the difference visible, and refuses to call a run proof when the command
never failed before or still fails after.

    py scripts/evidence_harness.py --workdir <ws> --command "cargo test -p parser" --before <tree>
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

EVIDENCE_FILE = "evidence.json"
EVIDENCE_MARKDOWN = "evidence.md"


def _run(command, workdir, timeout=1800):
    done = subprocess.run(command, cwd=workdir, shell=True, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)
    tail = (done.stdout or "")[-4000:] + (done.stderr or "")[-2000:]
    return {"command": command, "exit_code": done.returncode, "passed": done.returncode == 0,
            "tail": tail[-3000:]}


def _tree_with_patch(before_tree, patch_text):
    """A copy of the pristine tree with the delivery applied, so nothing is disturbed."""
    if not os.path.isdir(before_tree):
        return None
    made = tempfile.mkdtemp(prefix="patched-")
    target = os.path.join(made, "tree")
    shutil.copytree(before_tree, target, symlinks=True,
                    ignore=shutil.ignore_patterns(".git", "node_modules", "build", "target"))
    patch_path = os.path.join(made, "delivery.patch")
    with open(patch_path, "w", encoding="utf-8", newline="") as handle:
        handle.write(patch_text)
    applied = subprocess.run(["git", "apply", "-p1", "--whitespace=nowarn", patch_path],
                             cwd=target, capture_output=True, text=True)
    if applied.returncode:
        stripped = subprocess.run(["git", "apply", "-p1", "-C1", "--whitespace=nowarn", patch_path],
                                  cwd=target, capture_output=True, text=True)
        if stripped.returncode:
            shutil.rmtree(made, ignore_errors=True)
            return None, applied.stderr[-500:]
    return target, None


def measure(workdir, command, before_tree=None, patch_path=None, timeout=1800):
    """Run the same command against the untouched tree and against the patched one."""
    workdir = os.path.abspath(workdir)
    before_tree = before_tree or os.path.join(workdir, "upstream")
    patch_path = patch_path or os.path.join(workdir, "_publication", "delivery.patch")
    if not os.path.exists(patch_path):
        patch_path = os.path.join(workdir, "delivery.patch")
    if not os.path.exists(patch_path):
        return {"status": "REFUSED", "why": "no delivery.patch: there is nothing to measure"}
    if not os.path.isdir(before_tree):
        return {"status": "REFUSED",
                "why": "no untouched tree to compare against: the proof would be the patch grading "
                       "itself"}
    patch_text = open(patch_path, encoding="utf-8", errors="replace").read()
    patched, problem = _tree_with_patch(before_tree, patch_text)
    if patched is None:
        return {"status": "REFUSED", "why": "the patch does not apply to the untouched tree: "
                                            + str(problem)[:300]}
    try:
        before = _run(command, before_tree, timeout)
        after = _run(command, patched, timeout)
    finally:
        shutil.rmtree(os.path.dirname(patched), ignore_errors=True)
    verdict, why = classify(before, after)
    record = {"status": verdict, "why": why, "command": command, "before": before, "after": after,
              "patch_bytes": len(patch_text), "measured_at": _now()}
    with open(os.path.join(workdir, EVIDENCE_FILE), "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=1, ensure_ascii=False)
    with open(os.path.join(workdir, EVIDENCE_MARKDOWN), "w", encoding="utf-8") as handle:
        handle.write(markdown(record))
    return record


def classify(before, after):
    """A difference is the proof. Identical outcomes prove nothing about this patch."""
    if before["passed"] and after["passed"]:
        return "NO_DIFFERENCE", ("the command passed before the patch as well, so it does not "
                                 "demonstrate the change")
    if not before["passed"] and after["passed"]:
        return "FIXED", "the command failed before the patch and passes after it"
    if before["passed"] and not after["passed"]:
        return "REGRESSION", "the command passed before the patch and fails after it"
    return "STILL_BROKEN", "the command fails before and after the patch"


HOST_PATH = re.compile(r"[A-Za-z]:[^\"'`\s]+")


def scrub(text):
    """Nothing a stranger reads should carry the machine this ran on.

    Measured 2026-11-13 on the first real submission: the evidence block quoted a Windows path from
    the laptop that produced it. A path from somebody's disk in a pull request reads as a machine
    talking, and it leaks where the work was done.
    """
    return HOST_PATH.sub(lambda match: os.path.basename(
        match.group(0).replace(chr(92), "/")), str(text))


def markdown(record):
    lines = ["## Command", "", "```", scrub(record["command"]), "```", "",
             "## Before the change", "",
             "```", "exit %s" % record["before"]["exit_code"],
             scrub(record["before"]["tail"][-1200:].strip()),
             "```", "", "## After the change", "",
             "```", "exit %s" % record["after"]["exit_code"],
             scrub(record["after"]["tail"][-1200:].strip()),
             "```", ""]
    return "\n".join(lines)


def _now():
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def main(argv=None):
    parser = argparse.ArgumentParser(description="Show the defect before and the fix after.")
    parser.add_argument("--workdir", default=".")
    parser.add_argument("--command", required=True,
                        help="the project's own test, or a reproduction of the reported defect")
    parser.add_argument("--before", help="untouched tree (default: <workdir>/upstream)")
    parser.add_argument("--patch")
    parser.add_argument("--timeout", type=float, default=1800)
    arguments = parser.parse_args(argv)
    record = measure(arguments.workdir, arguments.command, arguments.before, arguments.patch,
                     arguments.timeout)
    print(json.dumps({k: record[k] for k in ("status", "why") if k in record}, indent=1))
    return 0 if record.get("status") == "FIXED" else 1


if __name__ == "__main__":
    sys.exit(main())
