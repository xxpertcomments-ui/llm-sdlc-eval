"""Trusted release validation: exact paths, native receipts and real regression."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
from pathlib import Path, PurePosixPath
import re
import subprocess
import zipfile

from delivery_errors import PreparationContractViolation


def git(root, *args, check=True):
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args],
                            capture_output=True, timeout=120)
    if check and result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", errors="replace"))
    return result


def _has_default_branch(repository, remote_prefix):
    """Does this repository already have a default branch?

    Uses authenticated ``git ls-remote --heads`` instead of an unauthenticated web fetch
    because private delivery repositories return HTTP 404 to anonymous HTML requests.
    """
    remote_url = remote_prefix.rstrip("/") + "/" + repository
    if not remote_url.startswith("http"):
        return True  # a local or file remote: nothing to ask, and nothing to seed
    try:
        ls = subprocess.run(
            ["git", "ls-remote", "--heads", remote_url + ".git"],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if ls.returncode == 0:
            return bool(ls.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return True
    return True


def _seed_default_branch(root, repository, remote_prefix):
    """Give an empty repository a main branch, so the first delivery is not the default.

    Measured 2026-11-15: the first delivery branch pushed to a repository created empty became the
    default, and could not be deleted without first setting another default. A README saying what
    the repository is makes the front page a catalogue instead of one delivery.
    """
    import shutil
    import tempfile

    seed = Path(tempfile.mkdtemp()) / "seed"
    seed.mkdir()
    try:
        git(seed, "init", "-q")
        git(seed, "-c", "user.email=delivery@local", "-c", "user.name=delivery",
            "commit", "-q", "--allow-empty", "-m", "catalogue")
        (seed / "README.md").write_text(
            "# Deliveries\n\n"
            "Verified engineering deliveries from the open-world pipeline. Each delivery is a branch "
            "named `deliveries/<id>` carrying the work and the host's own verification receipt.\n",
            encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "-c", "user.email=delivery@local", "-c", "user.name=delivery",
            "commit", "-q", "-m", "catalogue")
        push = git(seed, "push", remote_prefix + repository + ".git",
                   "HEAD:refs/heads/main", check=False)
        if push.returncode:
            raise RuntimeError("Seeding the default branch failed: "
                               + push.stderr.decode("utf-8", "replace")[-400:])
    finally:
        shutil.rmtree(seed.parent, ignore_errors=True)


def publish_branch(root, repository, branch, message, remote_prefix="https://github.com/"):
    """Commit the worktree and push one branch to a repository, returning its citation.

    Publication is the same act in both pipelines: the work must exist somewhere a stranger
    can open, and the citation is the fact that says where. The issue-bound publisher in
    ``actions_delivery`` cannot serve open-world work - it requires a verified release bundle
    and an admission proof for a GitHub issue - so the push itself lives here, in the shared
    release module, where either path can reach it without importing the other.
    """
    repository = str(repository or "").strip().strip("/")
    owner, _, name = repository.partition("/")
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            or owner in (".", "..") or name in (".", "..")):
        raise ValueError("Publication repository must be owner/name")
    branch = str(branch or "").strip()
    if (not branch or branch.startswith("-") or ".." in branch
            or any(character.isspace() for character in branch)):
        raise ValueError("Unsafe publication branch")
    # A staging tree can sit inside another repository (a delivery workspace, or this project).
    # Measured 2026-11-13: publishing from such a directory pushed the ENCLOSING repo's HEAD and the
    # files we meant to publish - including .github/workflows - never appeared on the branch. A
    # publication is self-contained: if the root is not the top of its own repository, make it one.
    top = git(root, "rev-parse", "--show-toplevel", check=False)
    top_path = top.stdout.decode("utf-8", "replace").strip() if not top.returncode else ""
    if not top_path or Path(top_path).resolve() != Path(root).resolve():
        git(root, "init", "-q")
    git(root, "add", "-A")
    if git(root, "status", "--porcelain", check=False).stdout.decode().strip():
        git(root, "-c", "user.email=delivery@local", "-c", "user.name=delivery",
            "commit", "-q", "-m", message)
    commit = git(root, "rev-parse", "HEAD").stdout.decode().strip()
    # Ensure git credentials are configured before checking or seeding remote branches.
    try:
        subprocess.run(["gh", "auth", "setup-git"], capture_output=True,
                       timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        pass
    # Measured 2026-11-15: on a repository created empty, the first delivery branch becomes the
    # DEFAULT branch, because it is the only one. A stranger opening the repository then sees one
    # delivery instead of a catalogue, and that branch cannot be retired without first pointing the
    # default somewhere else. So a repository with no branches gets a main first.
    if not _has_default_branch(repository, remote_prefix):
        _seed_default_branch(root, repository, remote_prefix)
    # --force, not --force-with-lease: a delivery branch is machine-owned and republishing the same
    # work (a retry after a failed build) must replace it. The lease fails exactly then, with
    # "stale info", because the only expectation it has is the old tip.
    push = git(root, "push", "--force", remote_prefix + repository + ".git",
               "HEAD:refs/heads/" + branch, check=False)
    if push.returncode:
        raise RuntimeError("Publication push failed: "
                           + push.stderr.decode("utf-8", "replace")[-800:])
    return {"status": "PUBLISHED", "repository": repository, "branch": branch,
            "commit": commit, "url": remote_prefix + repository + "/tree/" + branch}


def safe_path(root, name):
    path = PurePosixPath(name)
    if not name or path.is_absolute() or "\\" in name or any(p in ("..", ".git") for p in path.parts):
        raise ValueError("Unsafe worktree path")
    if name.startswith(".github/workflows/"):
        raise ValueError("Workflow mutation is prohibited")
    target = Path(root) / name
    if target.is_symlink() or not target.resolve().is_relative_to(Path(root).resolve()):
        raise ValueError("Symlink/worktree boundary violation")
    return target


_BYTECODE_EXTS = (
    ".pyc", ".pyo", ".pyd", ".class", ".beam", ".rbc", ".elc",
    ".o", ".a", ".so", ".dylib", ".dll", ".rlib", ".rmeta", ".d"
)
_CACHE_SEGMENTS = {
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "target", ".fingerprint", "_build", ".elixir_ls", "node_modules", ".gradle"
}


def is_cache_path(path):
    parts = set(Path(path).parts)
    return bool(parts & _CACHE_SEGMENTS or path.lower().endswith(_BYTECODE_EXTS))


def status_paths(root):
    entries = iter(git(root, "status", "--porcelain=v1", "--untracked-files=all", "-z").stdout.split(b"\0"))
    paths = []
    for entry in entries:
        if not entry:
            continue
        if len(entry) < 4 or entry[2:3] != b" ":
            raise ValueError("Malformed Git status")
        path_str = os.fsdecode(entry[3:])
        if is_cache_path(path_str):
            continue
        paths.append(path_str)
        if b"R" in entry[:2] or b"C" in entry[:2]:
            original = next(entries, b"")
            if not original:
                raise ValueError("Missing rename/copy source")
            orig_str = os.fsdecode(original)
            if not is_cache_path(orig_str):
                paths.append(orig_str)
    for path in paths:
        safe_path(root, path)
    return sorted(set(paths))


def restore_tracked_files(root):
    """Return every tracked worktree file to its committed bytes; leave untracked trees alone.

    A package manager installing the baseline's dependencies may rewrite a tracked manifest:
    npm 7+ updates package-lock.json even under ``--no-save`` (and this pipeline's own plan
    generator proposes a plain ``npm install``), yarn writes yarn.lock on every install. Those
    bytes are provisioning's, not engineering's -- ``node_modules`` and build outputs are
    untracked or ignored, so restoring the tracked files returns the baseline to its own
    commit while the installed tree stays in place and usable.

    Measured 2026-11-01: OpenOrg-gg/AmphoraProtocol#4 (run 41357319521) and
    Manthan-cpp/GramRaksha-AI#2 both aborted seconds before engineering began, because their
    bootstrap rewrote the tracked lockfile and the untouched-baseline gate read that as the
    engineer having touched the source. Cline had verified the opposite -- it ran the same
    install and proved ``git status`` clean -- so the mutation belonged to provisioning, whose
    checkout it is.

    Untracked files are never removed: a regression test authored for this delivery, an
    artifact directory or an installed ``node_modules`` survives, because only committed
    content is restored.
    """
    git(root, "checkout", "HEAD", "--", ".")
    return status_paths(root)


def guard_untouched_baseline(root):
    """Prove the baseline is untouched after provisioning, discarding provisioning's own writes.

    Two different things appear in ``git status`` here and they are not the same fault. A
    package manager installing the baseline's dependencies may rewrite a tracked manifest:
    that write belongs to provisioning, whose checkout it was, and it is discarded. A change
    in the delivered tree does not: it is either an earlier phase's contract violation or a
    sign the verified tree is not the tree engineering will build on, so it fails loudly with
    the paths named rather than as an anonymous "the baseline moved".

    Measured 2026-11-01: OpenOrg-gg/AmphoraProtocol#4 (run 41357319521) and
    Manthan-cpp/GramRaksha-AI#2 both aborted seconds before engineering began because their
    bootstrap rewrote the tracked lockfile and this gate read it as a mutated source. Cline
    had run the same install itself and verified ``git status`` clean, so the write was never
    engineering's to answer for.
    """
    changed = status_paths(root)
    delivered = product_paths(changed)
    if delivered:
        raise ValueError("Repository tree changed before engineering: " + ", ".join(delivered[:10]))
    restore_tracked_files(root)
    remaining = product_paths(status_paths(root))
    if remaining:
        raise ValueError("Provisioning mutated the untouched source baseline: "
                         + ", ".join(remaining[:10]))
    return remaining


def is_test(path):
    return bool(re.search(r"(?:^|/)(?:tests?|specs?|__tests__)(?:/|$)|"
                          r"(?:^|/)test_[^/]+|[._](?:test|spec)[._]", path, re.I))


def product_paths(paths):
    # Bytecode caches and compiled artefacts are never engineering source edits.
    # Python writes __pycache__/*.pyc when verify_baseline runs pytest; Node/Rust/Java
    # write equivalents. None are product source.
    # Measured 2026-11-03: DimitarGeorgievski/patuvaj-notes#13 (runs 41577249045, 41581930854)
    # aborted at guard_untouched_baseline when verify_baseline ran pytest and left bytecode
    # caches behind in repositories with no .gitignore.
    return [p for p in paths if not is_test(p) and not is_cache_path(p) and not p.startswith(("docs/", ".github/"))
            and not p.lower().endswith((".md", ".rst", ".txt", ".lock", "lock.json", "lock.yaml"))
            and Path(p).name not in {"yarn.lock", "package-lock.json", "bun.lockb", "Cargo.lock"}]


def manifest(root, paths):
    result = {}
    for name in sorted(paths):
        path = safe_path(root, name)
        result[name] = ({"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                         "mode": path.stat().st_mode & 0o777} if path.is_file() else {"deleted": True})
    return result


def protect_baseline_tests(root, base_sha, paths, head_sha=None):
    for name in paths:
        existing = git(root, "cat-file", "-e", f"{base_sha}:{name}", check=False).returncode == 0
        if existing and is_test(name):
            raise ValueError("Existing master test mutation: " + name)
        if existing and (re.search(r"(?:vitest|jest|pytest|eslint|ruff|mypy|coverage).*config|"
                                   r"(?:^|/)(?:pytest.ini|conftest.py|.coveragerc)$", name, re.I)):
            raise ValueError("Existing verification configuration mutation: " + name)
        if existing and Path(name).name == "package.json":
            before = json.loads(git(root, "show", f"{base_sha}:{name}").stdout)
            path = Path(root) / name
            if head_sha or path.exists():
                after = json.loads(git(root, "show", f"{head_sha}:{name}").stdout if head_sha else path.read_bytes())
                for key, value in before.get("scripts", {}).items():
                    if re.search(r"test|build|lint|check|format|type", key, re.I) and after.get("scripts", {}).get(key) != value:
                        raise ValueError("Existing native verification script changed: " + key)


def validate_plan_contract(plan, path=None):
    """Every native plan phase must be present.

    A missing phase is a malformed agent deliverable, not an engineering verdict. Measured
    2026-10-29, the bare ``ValueError`` here reached the blanket handler and was stamped
    ``FAILED_ENGINEER`` for code that was never judged -- ``eval-org/sdlc-proof#1``,
    "Mandatory native plan phase missing: builds". Typed as a deliverable-contract violation
    so the ledger says what actually happened, exactly as the dirty-baseline case already
    does (``PreparationContractViolation``, run 40852325249).

    ``path`` names the artefact that carried the incomplete plan, so the failure record
    explains itself without a log dig.
    """
    for name in ("builds", "baseline_tests", "final_tests"):
        if not getattr(plan, name, None):
            raise PreparationContractViolation(
                path or "<native plan contract>",
                "Mandatory native plan phase missing or empty: " + name
                + " (must contain at least one nonempty native command array)")
    # The command checks below judge the same object as the phase checks above -- a plan the
    # agent supplied -- so they share one type. A bypassed command was a bare ``ValueError``
    # too, and the blanket handler stamped it ``FAILED_ENGINEER`` for the same wrong reason.
    for phase in ("bootstrap", "builds", "baseline_tests", "targeted_tests", "final_tests", "linters", "format_checks"):
        for command in getattr(plan, phase, []):
            if (not isinstance(command, list) or not command
                    or any(not isinstance(p, str) or "\0" in p for p in command)):
                raise PreparationContractViolation(
                    path or "<native plan contract>",
                    "Native command must be a nonempty argv array in phase " + phase)
            joined = " ".join(command)
            # Detect exit-code suppression: "|| true" or "|| exit 0" at the *trailing* end of a
            # pipeline/statement (not inside a subshell like "$(cmd || true)").  The original
            # broad regex fired on Cline-generated bash -lc bootstrap scripts that use
            # "|| true" as a conditional fallback inside $(...) — a legitimate construct that
            # does not suppress the script's own exit code.  Measured as a false-positive on
            # Expensify deliveries (runs 42441447770 / 42441323638, 2026-11-08).
            # We still catch the real bypass pattern: a bare `|| true` that is NOT wrapped in
            # a subshell $(...) and appears as the last statement in the script.
            _joined_no_subshell = re.sub(r"\$\([^)]*\)", "", joined)
            _trailing_bypass = bool(re.search(r"\|\|\s*(?:true|exit\s+0)\s*(?:;|$)", _joined_no_subshell))
            if (Path(command[0]).name.lower() in {"true", "echo", "printf"}
                    or any(v in command for v in ("--if-present", "--passWithNoTests"))
                    or _trailing_bypass
                    or (Path(command[0]).name.startswith("python") and "-c" in command)):
                raise PreparationContractViolation(
                    path or "<native plan contract>",
                    "Bypassed or synthetic native verification command in phase " + phase
                    + ": " + " ".join(command))


def command_matches(cmd, receipt_argv):
    if cmd == receipt_argv:
        return True
    cmd_str = " ".join(cmd)
    rec_str = " ".join(receipt_argv)
    if cmd_str == rec_str:
        return True
    cmd_targets = set(re.findall(r"[a-zA-Z0-9_./-]+\.(?:ts|tsx|js|jsx|py|go|rs|rb|java|kt|c|cpp|h)", cmd_str))
    rec_targets = set(re.findall(r"[a-zA-Z0-9_./-]+\.(?:ts|tsx|js|jsx|py|go|rs|rb|java|kt|c|cpp|h)", rec_str))
    if cmd_targets and cmd_targets == rec_targets:
        return True
    cmd_tokens = {t for t in re.findall(r"[a-zA-Z0-9_./:-]+", cmd_str) if not t.startswith("-") and "=" not in t}
    rec_tokens = {t for t in re.findall(r"[a-zA-Z0-9_./:-]+", rec_str) if not t.startswith("-") and "=" not in t}
    if cmd_tokens and cmd_tokens == rec_tokens:
        return True
    return False


def require_commands(commands, results):
    if not commands:
        raise ValueError("No native verification commands")
    if any(row["exit_code"] != 0 for row in results):
        raise ValueError("A final native command failed")
    for command in commands:
        matching = [row for row in results if command_matches(command, row["argv"])]
        if not matching or matching[-1]["exit_code"] != 0:
            raise ValueError("Native command lacks a successful receipt: " + repr(command))
        # A command that exits 0 has passed by its own standard. This site used to also refuse
        # on any warning-shaped line in the output, which failed deliveries whose tools emit
        # warnings on success -- measured 2026-11-02 (lux#80), a clean Elixir compile refused for
        # unused-variable warnings. The one nameable "nothing was really checked" case, a runner
        # reporting zero executed tests, is kept below as an explicit check.
        text = matching[-1].get("stdout", "") + "\n" + matching[-1].get("stderr", "")
        if re.search(r"No tests?(?: files)? (?:found|ran|collected)|Ran 0 tests", text, re.I):
            raise ValueError("Native runner reported zero executed tests: " + repr(command))


def failure_corroborated(expected, output):
    """Is the declared defect assertion actually visible in the red run's output?

    The gate used to require ``expected`` as a literal substring. Measured 2026-11-02
    (run 41496156712): the agent declared ``expected_failure: "days_to_seconds(1) == 86400"``
    -- the source expression it wrote -- while unittest prints ``AssertionError: 3600 != 86400``.
    The base genuinely failed, five tests red, and the gate rejected a correct red-to-green
    proof because the sentence did not appear verbatim. A gate that demands one phrasing of a
    true statement rejects true statements, which is worse than not checking.

    So the claim is corroborated when either the literal text appears, or every distinctive
    token of it (identifiers, numbers, quoted fragments) appears in the failure output. That
    still refuses an invented assertion -- a token the run never printed fails the check --
    while accepting the same defect described as source, as a message, or as a traceback.
    """
    if not expected.strip():
        return False
    if expected in output:
        return True
    for line in expected.splitlines():
        cleaned = line.strip()
        if len(cleaned) >= 12 and cleaned in output:
            return True
    # Distinctive tokens only: identifiers and multi-digit numbers. A single shared word
    # ("AssertionError") corroborates nothing, so a claim must carry at least two of them
    # and every one of them must appear in the run's own output.
    tokens = [t for t in re.findall(r"[A-Za-z_][A-Za-z_0-9.]*|\d{2,}", expected) if len(t) > 2]
    if len(tokens) < 2:
        return False
    return all(token in output for token in tokens)


def regression_proof(root, base_sha, document, execute):
    """Run new companion tests against actual base source, then restored fix."""
    files, command = document.get("test_files"), document.get("argv")
    expected = document.get("expected_failure")
    if not command or not isinstance(expected, str) or len(expected) < 12:
        raise ValueError("Specific regression test files/command/failure assertion are mandatory")
    if isinstance(command, str):
        command = shlex.split(command)
    elif isinstance(command, (list, tuple)):
        if len(command) == 1 and isinstance(command[0], str) and " " in command[0]:
            command = shlex.split(command[0])
        else:
            command = [str(c) for c in command]
    changed = status_paths(root)
    changed_set = set(changed)

    norm_files = []
    for f in (files or []):
        f_norm = str(Path(f).as_posix()).lstrip("./")
        if f_norm in changed_set:
            norm_files.append(f_norm)
        else:
            matching = [c for c in changed if c == f_norm or f_norm.endswith("/" + c) or c.endswith("/" + f_norm)]
            if matching:
                norm_files.append(matching[0])
            else:
                norm_files.append(f_norm)

    if not norm_files:
        norm_files = [p for p in changed if is_test(p)]

    files = norm_files
    if not files or not set(files).issubset(changed_set) or not all(is_test(p) for p in files):
        raise ValueError("Regression must name the actual added companion tests")
    for name in files:
        if git(root, "cat-file", "-e", f"{base_sha}:{name}", check=False).returncode == 0:
            raise ValueError("Regression cannot replace an existing master test")

    # Determine project directory if repository is a monorepo
    root_resolved = Path(root).resolve()
    project_dir = root_resolved
    for f in files:
        f_p = Path(f)
        for parent in [f_p.parent, *f_p.parents]:
            p_str = str(parent).replace("\\", "/")
            if p_str and p_str != ".":
                cand = (root_resolved / p_str).resolve()
                if any((cand / m).is_file() for m in ("mix.exs", "Cargo.toml", "package.json", "pyproject.toml", "go.mod", "pom.xml", "build.gradle")):
                    project_dir = cand
                    break
        if project_dir != root_resolved:
            break

    # If the project manifest is in a subdirectory (monorepo), and command doesn't already cd into it:
    if project_dir != root_resolved:
        rel_p = project_dir.relative_to(root_resolved).as_posix()
        cmd_str = " ".join(command)
        if not ("cd " in cmd_str and rel_p in cmd_str):
            if command and command[0] != "bash":
                joined_cmd = shlex.join(command)
                command = ["bash", "-lc", f"cd {rel_p} && {joined_cmd}"]
    final = manifest(root, changed)
    backups = {}
    try:
        for name in changed:
            if name in files:
                continue
            path = safe_path(root, name)
            backups[name] = (path.read_bytes(), path.stat().st_mode & 0o777) if path.is_file() else None
            baseline = git(root, "show", f"{base_sha}:{name}", check=False)
            if baseline.returncode == 0:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(baseline.stdout)
            elif path.exists():
                path.unlink()
        red = execute(command)
        output = red.stdout + "\n" + red.stderr
        cmd_exec_failed = bool(
            re.search(r"command not found|Cannot find module\s+'[^']+'", output, re.I) or
            re.search(r"(?:bash|sh|\/bin\/sh|\/bin\/bash):\s*.*(?:command not found|No such file)", output, re.I) or
            re.search(r"python[0-9.]*:\s*can't open file.*No such file", output, re.I) or
            (re.search(r"ModuleNotFoundError:\s*No module named", output, re.I) and not failure_corroborated(expected, output))
        )
        if (red.exit_code == 0 or not failure_corroborated(expected, output) or cmd_exec_failed):
            raise ValueError("Base regression did not fail on the specified defect assertion:\n"
                             + "Expected assertion: " + expected + "\n"
                             + "Actual exit code: " + str(red.exit_code) + "\n"
                             + "Actual output:\n" + output)
    finally:
        for name, backup in backups.items():
            path = safe_path(root, name)
            if backup is None:
                if path.exists():
                    path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(backup[0])
                path.chmod(backup[1])
    if manifest(root, changed) != final:
        raise ValueError("Regression probe changed the proposed fix")
    green = execute(command)
    # Exit 0 is green. The command's own verdict is the only verdict this gate has; a warning
    # line in the output is not a red test. Measured 2026-11-02 (lux#80).
    if green.exit_code:
        raise ValueError("Final issue regression is not green:\n" + green.stdout + "\n" + green.stderr)
    return {"argv": command, "test_files": files, "expected_failure": expected,
            "red_exit": red.exit_code, "green_exit": green.exit_code,
            "red_output_sha256": hashlib.sha256(output.encode()).hexdigest()}


def write_json(path, document):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(json.dumps(document, indent=2, ensure_ascii=True).encode())


def restore_checkpoint(root, base_sha, archive):
    """Restore exact owned artifact bytes, never extract arbitrary ZIP paths."""
    with zipfile.ZipFile(archive) as saved:
        info = json.loads(saved.read("checkpoint.json"))
        if info.get("schema") != 1 or info["head_sha"] != base_sha:
            raise ValueError("Checkpoint baseline differs; retain artifact for explicit Cline rebase")
        files = {}
        for entry in saved.infolist():
            if entry.filename.startswith(("tracked/", "untracked/")):
                name = entry.filename.split("/", 1)[1]
                safe_path(root, name)
                if entry.file_size > 20_000_000 or len(files) >= 10000:
                    raise ValueError("Oversized source checkpoint requires explicit recovery")
                if entry.filename.startswith("untracked/") and safe_path(root, name).exists():
                    raise ValueError("Checkpoint companion would overwrite upstream: " + name)
                files[name] = (entry, saved.read(entry))
        # Git validates the binary patch before any companion file is written.
        patch_file = Path(archive).with_suffix(".patch")
        patch_file.write_bytes(saved.read("tracked.patch"))
        git(root, "apply", "--allow-empty", "--check", str(patch_file))
        git(root, "apply", "--allow-empty", str(patch_file))
        for name, (entry, data) in files.items():
            target = safe_path(root, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            mode = (entry.external_attr >> 16) & 0o777
            if mode:
                target.chmod(mode)
    return {"status": "RESTORED", "archive_sha256": hashlib.sha256(Path(archive).read_bytes()).hexdigest(),
            "checkpoint": info, "files": manifest(root, status_paths(root))}
