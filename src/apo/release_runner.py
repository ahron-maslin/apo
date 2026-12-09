"""Runs a release the way a project's .apo/release.toml says, when you press Release.

The ticked branches are merged, the version bumped, the release committed and the tests
run in a scratch checkout of the release branch, so a step that fails leaves the branch
as it was. Only when the tests pass does the branch move (a fast-forward, in the checkout
that has it, which must be clean), the tag go on, and both get pushed in one atomic push.
Then local installs, and last a dashboard restart, since the release runs inside the
dashboard. Each step is recorded on the release's row as it goes, for its page.
"""
import json
import os
import pty
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from apo import changelog, config, db, release, verify

GIT_TIMEOUT = 60
FETCH_TIMEOUT = 60
PUSH_TIMEOUT = 300
TEST_TIMEOUT = 60 * 60
INSTALL_TIMEOUT = 15 * 60
LOG_LIMIT = 8000
POLL_SECONDS = 2
CI_POLL_SECONDS = 15
CI_START_TIMEOUT = 5 * 60
CI_TIMEOUT = 90 * 60
VERIFY_POLL_SECONDS = 20
VERIFY_TIMEOUT = 20 * 60
GH_TIMEOUT = 60
PUBLISH_TIMEOUT = 15 * 60
SIGNIN_TIMEOUT = 10 * 60
_SIGNIN_URL = re.compile(r"https://\S*/(?:auth|login)/\S+")
_SEP = "\x1f"
_LABELS = {
    "check": "Check the folder",
    "merge": "Merge the ticked branches",
    "prepare": "Bump the version and commit",
    "test": "Run the tests",
    "update": "Move {branch}",
    "tag": "Tag the release",
    "push": "Push to {remote}",
    "publish": "Publish to npm from here",
    "ci": "Follow {workflow} on GitHub",
    "verify": "Confirm it landed",
    "install": "Install locally",
}


class ReleaseError(Exception):
    """Why a release can't start."""


class _Stop(Exception):
    """Why a running release stopped, in words for its page."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _git_env() -> dict:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true", "GIT_MERGE_AUTOEDIT": "no"}


def _git(path, *args: str, timeout: float = GIT_TIMEOUT) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, env=_git_env())
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess([], 1, "", str(exc))


def _command(out: subprocess.CompletedProcess) -> str:
    """The command as you'd type it: git's -C <folder> left out."""
    args = [str(a) for a in (out.args if isinstance(out.args, (list, tuple)) else [out.args])]
    if len(args) > 2 and args[0] == "git" and args[1] == "-C":
        args = ["git", *args[3:]]
    return " ".join(shlex.quote(a) for a in args)


def _reason(out: subprocess.CompletedProcess, lines: int = 8) -> str:
    """Everything a failed command said about why (its last few lines), or that it said
    nothing, so an error never reads "no output"."""
    said = [line.rstrip() for line in (out.stderr or out.stdout or "").splitlines() if line.strip()]
    if not said:
        return f"{_command(out)} exited with {out.returncode} and printed nothing"
    return "\n".join(said[-lines:])


def _npm_said(log: str) -> str:
    """npm's own error lines from the last command in the log, without the pointer to its
    debug log, which only says where more is."""
    last = log.rsplit("\n$ ", 1)[-1]
    said = [line.rstrip() for line in last.splitlines()
            if re.match(r"npm (error|ERR!) ", line) and "A complete log" not in line
            and not re.fullmatch(r"npm (error|ERR!) \d{3}\s*", line)]
    return "\n".join(said[:6]) if said else _tail(last, 6)


def _npm_hint(said: str, package: str) -> str:
    if re.search(r"\bE40[14]\b|ENEEDAUTH|\b40[14] (Not Found|Unauthorized)", said):
        return (f"\nnpm answers 401 or 404 when the account signed in here isn't allowed to publish {package}: "
                f"check that `npm whoami` names one of its owners.")
    return ""


def _quick(command: list[str], cwd: str, timeout: float = GH_TIMEOUT) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(command, 1, "", str(exc))


def _tail(text: str, lines: int = 8) -> str:
    return "\n".join([line.rstrip() for line in text.splitlines() if line.strip()][-lines:])


def _sha(path, ref: str) -> str | None:
    out = _git(path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else None


def _is_ancestor(path, commit: str, of: str) -> bool:
    return _git(path, "merge-base", "--is-ancestor", commit, of).returncode == 0


def _folder(conn, project_id: int, repository_id: int) -> dict:
    folder = next((f for f in db.project_repositories(conn, project_id) if f["id"] == repository_id), None)
    if folder is None:
        raise ReleaseError("That folder isn't one of this project's.")
    return folder


def preflight(path: str, recipe: release.Recipe, tag: str | None, fetch: bool = False,
              failed: list | None = None) -> list[str]:
    """What stops a release from this folder now. fetch first asks the remote, so
    "behind" and whether the tag is taken are current rather than as of the last fetch.
    Only the branch is fetched: fetching every tag made git refuse over any old tag that
    differs from the remote's, which the release never touches. Commands that fail go
    in failed, for the release's output."""
    branch = recipe.branch
    local = _sha(path, f"refs/heads/{branch}")
    if not local:
        return [f"There's no {branch} branch here to release from."]
    problems = []
    blocked = changelog.checkout_blocked(branch, changelog.checkout_of(path, branch))
    if blocked:
        problems.append(blocked)
    fetched = False
    if fetch:
        out = _git(path, "fetch", recipe.remote, branch, timeout=FETCH_TIMEOUT)
        fetched = out.returncode == 0
        if not fetched:
            problems.append(f"Couldn't fetch {branch} from {recipe.remote}:\n{_reason(out)}")
            if failed is not None:
                failed.append(out)
    remote = _sha(path, f"refs/remotes/{recipe.remote}/{branch}")
    if remote and not _is_ancestor(path, remote, local):
        problems.append(f"{branch} is behind {recipe.remote}/{branch}: pull first, then release.")
    if tag and _sha(path, f"refs/tags/{tag}"):
        problems.append(f"The tag {tag} already exists. Delete it, or release a bigger bump.")
    elif tag and fetched:
        out = _git(path, "ls-remote", "--tags", recipe.remote, f"refs/tags/{tag}", timeout=FETCH_TIMEOUT)
        if out.returncode != 0:
            problems.append(f"Couldn't ask {recipe.remote} whether {tag} exists:\n{_reason(out)}")
            if failed is not None:
                failed.append(out)
        elif out.stdout.strip():
            problems.append(f"The tag {tag} is already on {recipe.remote}. Release a bigger bump, or delete it there.")
    return problems


def _items_in(conn, project_id: int, subjects: list[str], branches=()) -> list[dict]:
    """The project's items a release carries: those its commits name (#N), and those whose
    branch it merges."""
    found: dict[int, dict] = {}
    for subject in subjects:
        for ref in re.findall(r"#(\d+)\b", subject):
            item = db.get_decision_request(conn, int(ref))
            if item and item["project_id"] == project_id:
                found.setdefault(item["id"], {"id": item["id"], "title": item["title"]})
    merged = [m.group(1) for m in (re.match(r"Merge branch '([^']+)'", s) for s in subjects) if m]
    for item in db.items_by_branch(conn, project_id, [*merged, *branches]).values():
        found.setdefault(item["id"], {"id": item["id"], "title": item["title"]})
    return [found[key] for key in sorted(found)]


def shipping(conn, project_id: int, path: str, recipe: release.Recipe) -> dict:
    """What the branch has that the last release tag doesn't."""
    branch_ref = f"refs/heads/{recipe.branch}"
    out = _git(path, "describe", "--tags", "--abbrev=0", f"--match={recipe.tag.replace('{version}', '*')}", branch_ref)
    since = out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else None
    log = _git(path, "log", f"{since}..{branch_ref}" if since else branch_ref, "--max-count=300",
               f"--format=%h{_SEP}%p{_SEP}%s")
    rows = [line.split(_SEP) for line in log.stdout.splitlines() if line.count(_SEP) == 2] if log.returncode == 0 else []
    return {
        "since": since,
        "commits": [{"short": short, "subject": subject} for short, parents, subject in rows if len(parents.split()) < 2],
        "items": _with(_items_in(conn, project_id, [subject for _, _, subject in rows]),
                       _merged_since(conn, project_id, path, since, branch_ref)),
    }


def _merged_since(conn, project_id: int, path: str, since: str | None, branch_ref: str) -> list[dict]:
    """Items whose recorded merge is in this stretch of the branch: a fast-forward leaves
    no "Merge branch" commit, and the work's own commits may not name the item."""
    tagged = _git(path, "log", "-1", "--format=%cI", since) if since else None
    after = tagged.stdout.strip() if tagged is not None and tagged.returncode == 0 else None
    found = []
    for merge in db.project_item_merges(conn, project_id, since=after and
                                        datetime.fromisoformat(after).astimezone(timezone.utc).isoformat()):
        sha = merge["commit_sha"]
        if _git(path, "merge-base", "--is-ancestor", sha, branch_ref).returncode != 0:
            continue
        if since and _git(path, "merge-base", "--is-ancestor", sha, since).returncode == 0:
            continue
        item = db.get_decision_request(conn, merge["item_id"])
        if item:
            found.append({"id": item["id"], "title": item["title"]})
    return found


def unreleased_items(conn, project_id: int, path: str | None) -> list[dict]:
    """The items the next release of this folder would carry."""
    if not path:
        return []
    try:
        recipe = release.load_recipe(path)
    except release.RecipeError:
        return []
    return shipping(conn, project_id, path, recipe)["items"] if recipe else []


def default_notes(items: list[dict], commits: list[dict]) -> str:
    if items:
        return "\n".join(f"- {i['title']} (#{i['id']})" for i in items)
    return "\n".join(f"- {c['subject']}" for c in commits[:30])


def _with(items: list[dict], more: list[dict]) -> list[dict]:
    found = {i["id"]: i for i in [*items, *more]}
    return [found[key] for key in sorted(found)]


def release_page(conn, project_id: int, repository_id: int, part: str = "patch") -> dict:
    """Everything the Release page shows before you press it. Reads only: no fetch."""
    folder = _folder(conn, project_id, repository_id)
    path = folder["local_path"]
    page = {"folder": folder, "recipe": None, "error": None, "plan": None, "parts": {}, "problems": [],
            "shipping": None, "ready": [], "notes": "", "running": db.running_release(conn, folder["id"]),
            "setup": _open_setup_task(conn, project_id, folder["id"])}
    try:
        recipe = release.load_recipe(path)
        if recipe is None:
            page["recipe_branch"] = recipe_waiting(conn, project_id, path)
            return page
        page["recipe"] = recipe
        page["plan"] = plan = release.plan(recipe, path, part if part in release.PARTS else "patch")
    except release.RecipeError as exc:
        page["error"] = str(exc)
        return page
    page["parts"] = {p: release.next_version(plan["current"], p) for p in release.PARTS}
    page["problems"] = preflight(path, recipe, plan["tag"])
    page["shipping"] = shipping(conn, project_id, path, recipe)
    branches = [b for b in changelog.mergeable_branches(path)["branches"] if not b["unrelated"]]
    items = db.items_by_branch(conn, project_id, [b["branch"] for b in branches])
    page["ready"] = [{**b, "item": items.get(b["branch"]),
                      "note": f"- {items[b['branch']]['title']} (#{items[b['branch']]['id']})" if b["branch"] in items else None}
                     for b in branches]
    page["notes"] = default_notes(page["shipping"]["items"], page["shipping"]["commits"])
    return page


def recipe_waiting(conn, project_id: int, path: str) -> dict | None:
    """An unmerged branch that adds a recipe: set-up work finished but not merged yet,
    so merging it is the next step, not filing another setup task."""
    for b in changelog.mergeable_branches(path)["branches"]:
        if b["unrelated"]:
            continue
        found = _git(path, "cat-file", "-e", f"refs/heads/{b['branch']}:{release.RECIPE_PATH}")
        if found.returncode == 0:
            return {**b, "item": db.items_by_branch(conn, project_id, [b["branch"]]).get(b["branch"])}
    return None


def _label(key: str, recipe: release.Recipe) -> str:
    return _LABELS[key].format(branch=recipe.branch, remote=recipe.remote, workflow=recipe.workflow or "CI")


def _steps(recipe: release.Recipe, branches: list[str]) -> list[dict]:
    keys = ["check", *(["merge"] if branches else []), "prepare", "test", "update", "tag", "push"]
    if any(release.publishes_here(t) for t in recipe.targets):
        keys.append("publish")
    if recipe.workflow:
        keys.append("ci")
    if any(release.target_check(t, "0.0.0") for t in recipe.targets):
        keys.append("verify")
    if any(t.kind == "local-install" for t in recipe.targets):
        keys.append("install")
    return [{"key": key, "label": _label(key, recipe), "status": "pending", "detail": None} for key in keys]


def create(conn, project_id: int, repository_id: int, part: str = "patch", branches=(),
           notes: str | None = None) -> int:
    """Record a release about to run. Refuses in a preview (its folders are stand-ins, but
    the remote is real) and while this folder has one running."""
    if config.is_preview():
        raise ReleaseError("This is a preview dashboard, working on copies: release from the real one.")
    folder = _folder(conn, project_id, repository_id)
    running = db.running_release(conn, folder["id"])
    if running:
        raise ReleaseError(f"Release {running['version']} of this folder is still running.")
    path = folder["local_path"]
    try:
        recipe = release.load_recipe(path)
        if recipe is None:
            raise ReleaseError(f"There's no {release.RECIPE_PATH} in {path}.")
        plan = release.plan(recipe, path, part)
    except release.RecipeError as exc:
        raise ReleaseError(str(exc)) from None
    branches = [b for b in dict.fromkeys(branches or ()) if b]
    shipped = shipping(conn, project_id, path, recipe)
    items = _with(shipped["items"], _items_in(conn, project_id, [], branches))
    if notes is None:
        notes = default_notes(items, shipped["commits"])
    notes = notes.replace("\r\n", "\n").strip()
    release_id = db.create_release(conn, project_id, folder["id"], plan["part"], plan["current"], plan["next"],
                                   plan["tag"], steps=_steps(recipe, branches), branches=branches, notes=notes or None)
    db.add_release_items(conn, release_id, [i["id"] for i in items])
    return release_id


def start(release_id: int) -> None:
    threading.Thread(target=run, args=(release_id,), name=f"apo-release-{release_id}", daemon=True).start()


class _Job:
    def __init__(self, conn, row: dict):
        self.conn, self.id, self.steps = conn, row["id"], row["steps"]
        self.current: str | None = None
        self.log = ""

    def save(self, **fields) -> None:
        db.update_release(self.conn, self.id, steps=self.steps, **fields)

    def _step(self, key: str) -> dict:
        step = next((s for s in self.steps if s["key"] == key), None)
        if step is None:
            step = {"key": key, "label": _LABELS[key].split(" {")[0], "status": "pending", "detail": None}
            self.steps.append(step)
        return step

    def has(self, key: str) -> bool:
        return any(s["key"] == key for s in self.steps)

    def finished(self, key: str) -> bool:
        return any(s["key"] == key and s["status"] in ("done", "skipped") for s in self.steps)

    def signin(self, url: str | None, kind: str = "confirm") -> None:
        step = self._step(self.current)
        if url:
            step.update(signin=url, signin_kind=kind, detail=_SIGNIN_ASKS[kind][0])
        else:
            step.pop("signin", None)
            step.pop("signin_kind", None)
        self.save()

    def detail(self, text: str | None, url: str | None = None) -> None:
        step = self._step(self.current)
        step["detail"] = text
        if url:
            step["url"] = url
        self.save()

    def begin(self, key: str) -> None:
        self.current = key
        self._step(key)["status"] = "running"
        self.save()

    def done(self, detail: str | None = None, status: str = "done") -> None:
        step = self._step(self.current)
        step["status"], step["detail"] = status, detail
        self.save()

    def output(self, text: str) -> None:
        self.log = text[-LOG_LIMIT:]
        self.save(log=self.log)

    def record(self, out: subprocess.CompletedProcess) -> None:
        """A command and all it printed, in the release's output."""
        said = f"{out.stdout or ''}{out.stderr or ''}".rstrip()
        entry = f"$ {_command(out)}\n" + (f"{said}\n" if said else "") + f"(exit {out.returncode})"
        self.output(f"{self.log}\n{entry}" if self.log else entry)

    def fail(self, error: str) -> None:
        if self.current:
            self._step(self.current)["status"] = "failed"
        self.save(status="failed", error=error, finished_at=_now())


def _scratch_checkout(path: str, commit: str) -> tuple[str, str]:
    scratch = tempfile.mkdtemp(prefix="apo-release-")
    checkout = os.path.join(scratch, "checkout")
    out = _git(path, "worktree", "add", "--quiet", "--detach", checkout, commit)
    if out.returncode != 0:
        shutil.rmtree(scratch, ignore_errors=True)
        raise _Stop(f"Couldn't make a scratch checkout:\n{_reason(out)}")
    return scratch, checkout


def _remove_scratch(path: str, scratch: str) -> None:
    _git(path, "worktree", "remove", "--force", os.path.join(scratch, "checkout"))
    _git(path, "worktree", "prune")
    shutil.rmtree(scratch, ignore_errors=True)


_TERMINAL_NOISE = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_OTP_PROMPT = "Enter OTP:"
_SIGNIN_ASKS = {
    "confirm": ("Waiting for you to confirm with your security key", "Confirm the npm publish of {version}",
                "npm is waiting for your security key. Open the release to confirm."),
    "login": ("Waiting for you to sign in to npm", "Sign in to npm to publish {version}",
              "npm isn't signed in on this machine. Open the release to sign in."),
}


def _pump(terminal: int, log_path: str) -> threading.Thread:
    """Copy what a command prints to its terminal into the log, as plain lines."""
    def run() -> None:
        with open(log_path, "ab") as sink:
            while True:
                try:
                    data = os.read(terminal, 4096)
                except OSError:
                    break
                if not data:
                    break
                sink.write(_TERMINAL_NOISE.sub(b"", data).replace(b"\r\n", b"\n").replace(b"\r", b"\n"))
                sink.flush()
        os.close(terminal)
    reader = threading.Thread(target=run, daemon=True)
    reader.start()
    return reader


def _read_tail(log_path: str) -> str:
    with open(log_path, "rb") as log:
        log.seek(0, os.SEEK_END)
        log.seek(max(0, log.tell() - LOG_LIMIT * 4))
        return log.read().decode("utf-8", errors="replace")[-LOG_LIMIT:]


def _stop_process(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.kill()
    except OSError:
        pass


def _run_logged(command, cwd: str, job: _Job, timeout: float, env: dict | None = None, signin: str | None = None,
                prefix: str = "", terminal: bool = False) -> int:
    """Run a command, saving its output to the release every few seconds. With signin
    ("confirm" or "login"), a sign-in link in the output goes on the step for you to open,
    and the command is stopped if nobody confirms in time. terminal runs it in a
    pseudo-terminal: npm offers its link instead of an OTP prompt only to a terminal."""
    fd, log_path = tempfile.mkstemp(prefix="apo-release-", suffix=".log")
    reader = None
    try:
        if terminal and os.name == "posix":
            os.close(fd)
            ours, theirs = pty.openpty()
            try:
                proc = subprocess.Popen(command, shell=isinstance(command, str), cwd=cwd, env=env,
                                        stdin=theirs, stdout=theirs, stderr=theirs, start_new_session=True)
            except BaseException:
                os.close(ours)
                raise
            finally:
                os.close(theirs)
            reader = _pump(ours, log_path)
        else:
            with os.fdopen(fd, "ab") as sink:
                proc = subprocess.Popen(command, shell=isinstance(command, str), cwd=cwd, env=env,
                                        stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT,
                                        start_new_session=os.name == "posix")
        started = time.monotonic()
        asked_at = None
        while True:
            try:
                code = proc.wait(timeout=POLL_SECONDS)
                break
            except subprocess.TimeoutExpired:
                output = _read_tail(log_path)
                job.output(prefix + output)
                if terminal and _OTP_PROMPT in output:
                    _stop_process(proc)
                    proc.wait()
                    raise _Stop("npm asked for a one-time password from an authenticator app, which apo can't type "
                                "in for you. npm offers a link to confirm in instead only when the account's two-factor "
                                "uses a security key or passkey: add one on npmjs.com, or publish this version yourself "
                                "with npm publish --otp=<code> from the tag.")
                if signin and asked_at is None:
                    found = _SIGNIN_URL.search(output)
                    if found:
                        asked_at = time.monotonic()
                        job.signin(found.group(0), signin)
                if asked_at is not None and time.monotonic() - asked_at > SIGNIN_TIMEOUT:
                    _stop_process(proc)
                    proc.wait()
                    raise _Stop(f"Nobody confirmed the sign-in within {_minutes(SIGNIN_TIMEOUT)}, so it was stopped.")
                if time.monotonic() - started > timeout:
                    _stop_process(proc)
                    proc.wait()
                    raise _Stop(f"It ran past {_minutes(timeout)} and was stopped.")
        if reader:
            reader.join(5)
        job.output(prefix + _read_tail(log_path))
        if asked_at is not None:
            job.signin(None)
        return code
    finally:
        if reader:
            reader.join(5)
        os.unlink(log_path)


def _minutes(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def _run_tests(command: str, cwd: str, job: _Job) -> int:
    """The recipe's test command, through the shell. apo's own settings stay out of its
    environment, so a project's tests (apo's included) can't reach the live data."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("APO_")}
    try:
        return _run_logged(command, cwd, job, TEST_TIMEOUT, env=env)
    except _Stop as stop:
        raise _Stop(f"The tests: {stop} Nothing was tagged or pushed.") from None


def _last_output_line(text: str) -> str | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:200] if lines else None


def _restart_dashboard(venv: Path) -> None:
    """Restart the dashboard this release ran in, from the copy just installed. Detached,
    and after a pause, so the release's page can say it's done first."""
    if os.name != "posix":
        return
    apo_bin = venv / "bin" / "apo"
    apo = shlex.quote(str(apo_bin)) if apo_bin.exists() else "apo"
    subprocess.Popen(["sh", "-c", f"sleep 3; {apo} dashboard stop; {apo} dashboard start"], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)


class _Release:
    """What the steps of one run share."""

    def __init__(self, conn, row: dict, job: _Job):
        self.conn, self.row, self.job = conn, row, job
        folder = db.get_repository(conn, row["repository_id"])
        self.path = folder["local_path"] if folder else None
        self.recipe: release.Recipe | None = None
        self.scratch: str | None = None
        self.version, self.tag = row["version"], row["tag"]
        self.commit: str | None = row["commit_sha"]


def _before_push(r: _Release) -> None:
    job, path, row = r.job, r.path, r.row
    job.begin("check")
    if path is None:
        raise _Stop("This release's folder isn't registered any more.")
    recipe = release.load_recipe(path)
    if recipe is None:
        raise _Stop(f"There's no {release.RECIPE_PATH} here any more.")
    failed: list = []
    problems = preflight(path, recipe, row["tag"], fetch=True, failed=failed)
    for out in failed:
        job.record(out)
    if problems:
        raise _Stop("\n".join(problems))
    branch = recipe.branch
    base = _sha(path, f"refs/heads/{branch}")
    job.done()

    job.begin("merge" if row["branches"] else "prepare")
    r.scratch, checkout = _scratch_checkout(path, base)
    if row["branches"]:
        for name in row["branches"]:
            merged = changelog.merge_into(checkout, name, branch)
            if not merged["ok"]:
                raise _Stop(merged["error"])
        job.done(", ".join(row["branches"]))
        job.begin("prepare")
        recipe = release.load_recipe(checkout) or recipe
    r.recipe = recipe
    current = release.current_version(recipe, checkout)
    version = release.next_version(current, row["part"])
    tag = release.tag_for(recipe, version)
    if (version, tag) != (row["version"], row["tag"]):
        if _sha(path, f"refs/tags/{tag}"):
            raise _Stop(f"The tag {tag} already exists. Delete it, or release a bigger bump.")
        job.save(previous_version=current, version=version, tag=tag)
    r.version, r.tag = version, tag
    files = release.bump_version(recipe, checkout, version)
    notes = row["notes"]
    _git(checkout, "add", "--", *files)
    out = _git(checkout, "commit", "--quiet", "-m", f"Release {version}" + (f"\n\n{notes}" if notes else ""))
    if out.returncode != 0:
        job.record(out)
        raise _Stop(f"Couldn't commit the version bump:\n{_reason(out)}")
    release_sha = _sha(checkout, "HEAD")
    job.done(f"{current} → {version} in {', '.join(files)}")

    job.begin("test")
    command = release.tests_to_run(recipe, path)
    if not command:
        job.done("The recipe has no test command.", status="skipped")
    else:
        code = _run_tests(command, checkout, job)
        if code != 0:
            raise _Stop(f"The tests failed (exit {code}). Nothing was tagged or pushed, and {branch} is as it was. "
                        f"The end of their output:\n{_tail(job.log, 6)}")
        job.done(_last_output_line(job.log))

    job.begin("update")
    main_checkout = changelog.checkout_of(path, branch)
    if main_checkout:
        blocked = changelog.checkout_blocked(branch, main_checkout)
        if blocked:
            raise _Stop(f"{blocked} Nothing was tagged or pushed.")
        out = _git(main_checkout, "merge", "--ff-only", "--quiet", release_sha)
    else:
        out = _git(path, "update-ref", "-m", f"release {version}", f"refs/heads/{branch}", release_sha, base)
    if out.returncode != 0:
        job.record(out)
        raise _Stop(f"{branch} couldn't be moved to the release, so nothing was tagged or pushed; release again. "
                    f"Usually it changed while the release was being prepared. git said:\n{_reason(out)}")
    job.done(f"{branch} is at {release_sha[:7]}")
    for name, item in db.items_by_branch(job.conn, row["project_id"], row["branches"]).items():
        db.record_item_merge(job.conn, item["id"], row["repository_id"], name, branch, _sha(path, f"refs/heads/{name}"))

    job.begin("tag")
    out = _git(path, "tag", "-a", tag, "-m", version + (f"\n\n{notes}" if notes else ""), release_sha)
    if out.returncode != 0:
        job.record(out)
        raise _Stop(f"Couldn't tag {tag}; {branch} has the release commit, so tag and push it by hand. "
                    f"git said:\n{_reason(out)}")
    job.done(tag)

    job.begin("push")
    out = _git(path, "push", "--atomic", recipe.remote, f"refs/heads/{branch}:refs/heads/{branch}",
               f"refs/tags/{tag}:refs/tags/{tag}", timeout=PUSH_TIMEOUT)
    if out.returncode != 0:
        job.record(out)
        raise _Stop(f"The push failed. {branch} and {tag} are ready here; push them with "
                    f"git push --atomic {recipe.remote} {branch} {tag}. git said:\n{_reason(out)}")
    r.commit = release_sha
    job.done(f"{branch} and {tag}" + (f"; the tag starts {recipe.workflow}" if recipe.workflow else ""))
    job.save(commit_sha=release_sha)


def _npm_env() -> dict:
    """npm without colours or a progress bar to clutter the output. Not browser=false:
    npm waits between its checks for your confirmation on a timer that doesn't keep it
    running, and only its "Press ENTER to open in the browser" prompt does; without
    the prompt it exits at once with "Exit handler never called!"."""
    return {**os.environ, "npm_config_color": "false", "npm_config_progress": "false", "NO_COLOR": "1",
            "TERM": "dumb"}


def _publish_here(r: _Release) -> None:
    """npm publish from a checkout of the tag, for a package CI can't publish yet (npm
    trusted publishing needs the package to exist). An account with a security key
    gets a link to confirm in; npm waits for it, and so does this."""
    job = r.job
    targets = [t for t in r.recipe.targets if release.publishes_here(t)]
    job.begin("publish")
    scratch, checkout = _scratch_checkout(r.path, r.tag)
    try:
        whoami = _quick(release.npm_whoami_command(), checkout)
        job.record(whoami)
        if whoami.returncode != 0:
            command = release.npm_login_command()
            try:
                code = _run_logged(command, checkout, job, SIGNIN_TIMEOUT + 60, env=_npm_env(), signin="login",
                                   prefix=f"{job.log}\n$ {' '.join(command)}\n", terminal=True)
            except _Stop as stop:
                raise _Stop(f"Signing in to npm: {stop} The tag is pushed; Retry asks again.") from None
            if code != 0:
                raise _Stop(f"Signing in to npm failed; the tag is pushed, so Retry asks again. "
                            f"npm said:\n{_npm_said(job.log)}")
        command = release.install_dependencies_command(checkout)
        try:
            code = _run_logged(command, checkout, job, INSTALL_TIMEOUT, prefix=f"{job.log}\n$ {' '.join(command)}\n")
        except _Stop as stop:
            raise _Stop(f"Installing the package's dependencies: {stop} The tag is pushed; Retry publishes again.") from None
        if code != 0:
            raise _Stop(f"Installing the package's dependencies failed; the tag is pushed, so Retry publishes again. "
                        f"npm said:\n{_npm_said(job.log)}")
        for target in targets:
            command = release.publish_command(target)
            try:
                code = _run_logged(command, checkout, job, PUBLISH_TIMEOUT, env=_npm_env(), signin="confirm",
                                   terminal=True,
                                   prefix=f"{job.log}\n$ {' '.join(command)}\n")
            except _Stop as stop:
                raise _Stop(f"npm publish of {target.package}: {stop} The tag is pushed; Retry asks again.") from None
            if code != 0:
                said = _npm_said(job.log)
                raise _Stop(f"npm publish of {target.package} failed; the tag is pushed, so Retry publishes again. "
                            f"npm said:\n{said}{_npm_hint(said, target.package)}")
        job.done(", ".join(f"Published {t.package}@{r.version} to npm" for t in targets))
    finally:
        _remove_scratch(r.path, scratch)


FAILURE_NOTICE_HOURS = 1


def failures_due(conn) -> list[dict]:
    """A browser notification for each release that stopped, once per time it stopped.
    Outside the interruption budget, as you started it; only for the last hour, so
    failures from before this was here don't all arrive at once."""
    since = (datetime.now(timezone.utc) - timedelta(hours=FAILURE_NOTICE_HOURS)).isoformat()
    found = []
    for row in conn.execute("SELECT id FROM releases WHERE status IN ('failed', 'interrupted') AND finished_at >= ?",
                            (since,)).fetchall():
        item = db.get_release(conn, row["id"])
        key = f"release-failed:{item['id']}:{item['finished_at']}"
        if db.get_ui_state(conn, key):
            continue
        db.set_ui_state(conn, key, _now())
        stopped = next((s for s in item["steps"] if s["status"] in ("failed", "running")), None)
        said = (item["error"] or "").strip().splitlines()
        found.append({"key": f"release-{item['id']}-failed", "href": f"/releases/{item['id']}",
                      "title": f"{db.get_project_name(conn, item['project_id'])} {item['version']}: the release "
                               + ("failed" if item["status"] == "failed" else "was cut off"),
                      "body": (f"Stopped at {stopped['label']}" if stopped else "Stopped")
                              + (f": {said[0][:160]}" if said else "")})
    return found


def signins_due(conn) -> list[dict]:
    """Browser notifications for releases waiting on you to confirm a sign-in, once each.
    They skip the interruption budget: you started the release and it's stuck on you."""
    found = []
    for row in conn.execute("SELECT id FROM releases WHERE status = 'running'").fetchall():
        item = db.get_release(conn, row["id"])
        for step in item["steps"]:
            if step.get("signin") and step["status"] == "running":
                key = f"release-signin:{item['id']}:{step['signin']}"
                if db.get_ui_state(conn, key):
                    continue
                db.set_ui_state(conn, key, _now())
                _, title, body = _SIGNIN_ASKS[step.get("signin_kind") or "confirm"]
                found.append({"key": f"release-{item['id']}-signin", "href": f"/releases/{item['id']}",
                              "title": title.format(version=item["version"]), "body": body})
    return found


def _gh_api(path: str, endpoint: str) -> str | None:
    """`gh api` in the repo, so {owner}/{repo} mean its GitHub repository. None when gh
    isn't there, isn't signed in, or GitHub says no."""
    try:
        out = subprocess.run([config.gh_bin(), "api", endpoint], cwd=path, capture_output=True, text=True,
                             errors="replace", timeout=GH_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def _gh_json(path: str, endpoint: str) -> dict | None:
    text = _gh_api(path, endpoint)
    try:
        return json.loads(text) if text is not None else None
    except ValueError:
        return None


_CONCLUSIONS = {"success": "passed", "failure": "failed", "cancelled": "cancelled", "skipped": "skipped",
                "timed_out": "timed out"}


def _jobs_line(jobs: list[dict]) -> str:
    def state(j):
        if j.get("status") == "completed":
            return _CONCLUSIONS.get(j.get("conclusion"), j.get("conclusion") or "done")
        return "running" if j.get("status") == "in_progress" else "waiting"
    return ", ".join(f"{j.get('name')} {state(j)}" for j in jobs)


def _follow_ci(r: _Release) -> None:
    """Follow the workflow run the tag started, through to its end."""
    job, path, workflow, tag = r.job, r.path, r.recipe.workflow, r.tag
    job.begin("ci")
    repo = "repos/{owner}/{repo}"
    runs = f"{repo}/actions/workflows/{quote(workflow, safe='')}/runs?branch={quote(tag, safe='')}&per_page=1"
    started = time.monotonic()
    while True:
        listing = _gh_json(path, runs)
        if listing is None:
            job.done("Couldn't ask GitHub (gh isn't installed or signed in), so it wasn't followed.", status="skipped")
            return
        if listing.get("workflow_runs"):
            run = listing["workflow_runs"][0]
            break
        if time.monotonic() - started > CI_START_TIMEOUT:
            raise _Stop(f"{workflow} hadn't started for {tag} after {CI_START_TIMEOUT // 60} minutes. "
                        f"The tag is pushed: look at the repository's Actions.")
        job.detail(f"Waiting for {workflow} to start")
        time.sleep(CI_POLL_SECONDS)
    endpoint = f"{repo}/actions/runs/{run['id']}"
    jobs: list[dict] = []
    while True:
        jobs = (_gh_json(path, f"{endpoint}/jobs") or {}).get("jobs") or jobs
        job.detail(_jobs_line(jobs) or "Started", url=run.get("html_url"))
        if run.get("status") == "completed":
            break
        if time.monotonic() - started > CI_TIMEOUT:
            raise _Stop(f"{workflow} was still running after {CI_TIMEOUT // 60} minutes. The tag is pushed; "
                        f"Retry follows it again.")
        time.sleep(CI_POLL_SECONDS)
        run = _gh_json(path, endpoint) or run
    if run.get("conclusion") != "success":
        failed = next((j for j in jobs if j.get("conclusion") not in ("success", "skipped", None)), None)
        if failed:
            log = _gh_api(path, f"{repo}/actions/jobs/{failed['id']}/logs")
            if log:
                job.output(f"--- {failed.get('name')}, on GitHub ---\n{log}")
        where = f" in {failed.get('name')}" if failed else ""
        raise _Stop(f"{workflow} {_CONCLUSIONS.get(run.get('conclusion'), 'failed')}{where}. The tag {tag} is pushed, "
                    f"but what the workflow publishes didn't go out.")
    job.done(_jobs_line(jobs) or "Passed")


def _confirm_targets(r: _Release) -> None:
    """Ask each published target for the new version until all have it."""
    job, version = r.job, r.version
    checks = [(release.target_label(t), release.target_check(t, version)) for t in r.recipe.targets]
    checks = [(label, check) for label, check in checks if check]
    job.begin("verify")
    waiting, last = dict(checks), {}
    started = time.monotonic()
    while True:
        for label, check in list(waiting.items()):
            result = verify.run_check(check, r.path)
            last[label] = result.detail
            if result.ok:
                del waiting[label]
        if not waiting:
            break
        if time.monotonic() - started > VERIFY_TIMEOUT:
            raise _Stop(f"Still no {version} after {VERIFY_TIMEOUT // 60} minutes: "
                        + "; ".join(f"{label}: {last[label]}" for label in waiting)
                        + ". It may yet arrive; Retry checks again.")
        landed = [label for label, _ in checks if label not in waiting]
        job.detail((f"{', '.join(landed)} {'has' if len(landed) == 1 else 'have'} it. " if landed else "")
                   + f"Waiting on {', '.join(waiting)}")
        time.sleep(VERIFY_POLL_SECONDS)
    labels = [label for label, _ in checks]
    job.done(f"{', '.join(labels)} {'has' if len(labels) == 1 else 'have'} {version}")


def _install(r: _Release) -> None:
    job, version = r.job, r.version
    installs = [t for t in r.recipe.targets if t.kind == "local-install"]
    job.begin("install")
    for target in installs:
        label = release.target_label(target)
        try:
            out = subprocess.run(release.install_command(target, r.path, r.tag), capture_output=True, text=True,
                                 errors="replace", timeout=INSTALL_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as exc:
            raise _Stop(f"Couldn't install into {label}: {exc}. The release itself is pushed.") from None
        job.record(out)
        if out.returncode != 0:
            raise _Stop(f"Installing into {label} failed; the release itself is pushed. pip said:\n{_reason(out)}")
        if release.installed_version(target) != version:
            raise _Stop(f"{label} doesn't have {version} after installing. The release itself is pushed.")
    job.done(", ".join(release.target_label(t) for t in installs))


_AFTER_PUSH = (("publish", _publish_here), ("ci", _follow_ci), ("verify", _confirm_targets), ("install", _install))


def run(release_id: int) -> None:
    conn = db.get_connection()
    row = db.get_release(conn, release_id)
    if row is None or row["status"] != "running":
        return
    job = _Job(conn, row)
    job.log = row["log"] or ""
    r = _Release(conn, row, job)
    try:
        if not job.finished("push"):
            _before_push(r)
        else:
            if r.path is None:
                raise _Stop("This release's folder isn't registered any more.")
            r.recipe = release.load_recipe(r.path)
            if r.recipe is None:
                raise _Stop(f"There's no {release.RECIPE_PATH} here any more.")
        for key, step in _AFTER_PUSH:
            if job.has(key) and not job.finished(key):
                step(r)
        job.save(status="done", commit_sha=r.commit, finished_at=_now())
        db.record_event(conn, verb="release.published", actor="human", project_id=row["project_id"],
                        summary=f"Released {r.version} ({r.tag})")
    except (_Stop, release.RecipeError) as stop:
        job.fail(str(stop))
    except Exception as exc:  # noqa: BLE001 - a release must end up failed, never stuck running
        job.fail(f"The release stopped unexpectedly: {exc}")
    finally:
        if r.scratch:
            _remove_scratch(r.path, r.scratch)
    final = db.get_release(conn, release_id)
    if final["status"] == "failed":
        db.record_event(conn, verb="release.failed", actor="human", project_id=row["project_id"], importance=2,
                        summary=f"Release {final['version']} failed: {final['error']}")
        return
    restart = next((t for t in r.recipe.targets if t.kind == "local-install" and t.restart_dashboard), None)
    if restart:
        _restart_dashboard(Path(restart.venv).expanduser())


def _pushed(row: dict) -> bool:
    return any(s["key"] == "push" and s["status"] == "done" for s in row["steps"])


def retry(conn, release_id: int) -> None:
    """Run a stopped release again from the step that stopped it. Only once it's pushed:
    before that nothing changed, so releasing again is the same and simpler."""
    if config.is_preview():
        raise ReleaseError("This is a preview dashboard, working on copies: retry from the real one.")
    row = db.get_release(conn, release_id)
    if row is None or row["status"] not in ("failed", "interrupted"):
        raise ReleaseError("Only a release that stopped can be retried.")
    if not _pushed(row):
        raise ReleaseError("Nothing was pushed, so there's nothing to pick up: release again instead.")
    if db.running_release(conn, row["repository_id"]):
        raise ReleaseError("Another release of this folder is running.")
    first = next((s for s in row["steps"] if s["status"] not in ("done", "skipped")), None)
    for step in row["steps"]:
        if step["status"] not in ("done", "skipped"):
            step.update(status="pending", detail=None)
    marker = f"── Retry from {first['label'] if first else 'where it stopped'}, {datetime.now().astimezone():%H:%M} ──"
    log = f"{row['log'].rstrip()}\n\n{marker}\n" if row["log"] else f"{marker}\n"
    db.update_release(conn, release_id, status="running", error=None, finished_at=None, steps=row["steps"], log=log)


def hand_off(conn, release_id: int) -> int:
    """File a task for an agent to fix what stopped a release, with what it needs to start
    cold. One task per release."""
    row = db.get_release(conn, release_id)
    if row is None or row["status"] not in ("failed", "interrupted"):
        raise ReleaseError("Only a release that stopped can be handed to an agent.")
    if row["task_id"]:
        return row["task_id"]
    stopped = next((s for s in row["steps"] if s["status"] in ("failed", "running")), None)
    where = stopped["label"] if stopped else "a step"
    marks = {"done": "done", "skipped": "skipped", "failed": "FAILED", "running": "stopped here", "pending": "not run"}
    lines = [
        f'Release {row["version"]} ({row["tag"]}) stopped at "{where}".', "",
        row["error"] or "", "",
        "Steps:",
        *(f"- {s['label']}: {marks.get(s['status'], s['status'])}" + (f" ({s['detail']})" if s.get("detail") else "")
          for s in row["steps"]),
        "",
        f"The release recipe is {release.RECIPE_PATH}; `apo release check` shows what a release does.",
        (f"The tag {row['tag']} is already pushed. Fix the cause; then the human presses Retry on the release's "
         f"page (/releases/{row['id']}), which runs the steps after the push again." if _pushed(row) else
         "Nothing was pushed and the main branch is as it was. Fix the cause and commit it; then the human "
         "releases again from the project's page."),
    ]
    if row["log"]:
        lines += ["", "Last output:", "```", row["log"][-4000:].strip(), "```"]
    task_id = db.create_task(conn, project_id=row["project_id"], title=f"Fix release {row['version']}: {where.lower()} failed",
                             detail="\n".join(lines), repository_id=row["repository_id"])
    db.update_release(conn, release_id, task_id=task_id)
    return task_id


def detect(path: str) -> dict:
    """What a folder looks like it ships, from its files: the names a setup agent starts
    from. Reads only."""
    root = Path(path)
    found = {"pypi": None, "npm": None, "cloudflare": None, "workflows": []}
    try:
        found["pypi"] = (release.tomllib.loads((root / "pyproject.toml").read_text()).get("project") or {}).get("name")
    except (OSError, ValueError):
        pass
    try:
        found["npm"] = json.loads((root / "package.json").read_text()).get("name")
    except (OSError, ValueError, AttributeError):
        pass
    try:
        found["cloudflare"] = release.tomllib.loads((root / "wrangler.toml").read_text()).get("name")
    except (OSError, ValueError):
        for name in ("wrangler.json", "wrangler.jsonc"):
            try:
                found["cloudflare"] = json.loads((root / name).read_text()).get("name")
                break
            except (OSError, ValueError, AttributeError):
                continue
    workflows = root / ".github" / "workflows"
    found["workflows"] = sorted(p.name for p in workflows.glob("*.y*ml")) if workflows.is_dir() else []
    return found


def _recipe_example() -> str:
    from importlib.resources import files
    guide = (files("apo") / "resources" / "guide.md").read_text(encoding="utf-8")
    section = guide[guide.index("## Releases"):]
    section = section[:section.index("\n## ", 1)]
    return "\n".join(line for line in section.splitlines() if line.startswith("    ") or not line.strip()).strip("\n")


def _setup_brief(folder: dict, found: dict) -> str:
    here = []
    if found["pypi"]:
        here.append(f"- pyproject.toml: a Python package named {found['pypi']}")
    if found["npm"]:
        here.append(f"- package.json: an npm package named {found['npm']}")
    if found["cloudflare"]:
        here.append(f"- wrangler config: a Cloudflare project named {found['cloudflare']}")
    if found["workflows"]:
        here.append(f"- GitHub workflows: {', '.join(found['workflows'])}")
    if not here:
        here.append("- No pyproject.toml, package.json or wrangler config, and no GitHub workflows: work out how it "
                    "ships from the README and the code.")
    return "\n".join([
        f"Set up releases for this folder ({folder['local_path']}), so the Release button on the project's page in "
        f"apo can ship it: bump, test, tag, push, and land everywhere it ships, with nothing left for the human but "
        f"the steps you file.",
        "",
        "What's here:",
        *here,
        "",
        "Steps:",
        "1. Work out where this project ships: PyPI, npm, a deployed site (Cloudflare or another host), a local "
        "install on this machine, or several. If that's genuinely unclear, file a decision (create_decision_request) "
        "and carry on with what is clear.",
        f"2. Write {release.RECIPE_PATH} (the format is below). List every file that holds the version, the one it's "
        "read from first. Give a test command that passes on a clean checkout; {repo} in it is this folder, for a "
        "virtualenv that lives here. Name the workflow the tag starts under [ci]. Add a target for each place it ships.",
        "3. Write the GitHub Actions workflow a pushed tag starts (on: push: tags matching the recipe's tag, v* by "
        "default). It runs the tests, then publishes, with no long-lived tokens where the registry allows it:",
        "   - PyPI: trusted publishing. `permissions: id-token: write` on the publishing job, and "
        "pypa/gh-action-pypi-publish.",
        "   - npm: trusted publishing. `permissions: id-token: write`, npm 11.5.1 or later, and no NODE_AUTH_TOKEN or "
        "token in .npmrc (either makes npm skip it). npm only lets you add a trusted publisher to a package that "
        "already exists: if this one isn't on npm yet (https://registry.npmjs.org/<name> answers 404), set "
        'publish = "local" on its target, so its first release runs npm publish here and the release page asks the '
        "human to confirm with their security key. Note in the recipe that it can move to the workflow once trusted "
        "publishing is set up.",
        "   - Cloudflare: wrangler deploy (or wrangler pages deploy), with CLOUDFLARE_API_TOKEN and "
        "CLOUDFLARE_ACCOUNT_ID from the repository's secrets.",
        "4. For each thing only the human can do, file an action request (create_action_request) with the link, the "
        "exact values to enter, and a verify check where one fits:",
        "   - PyPI trusted publisher: https://pypi.org/manage/project/<name>/settings/publishing/, or for a project "
        "not on PyPI yet a pending publisher at https://pypi.org/manage/account/publishing/. Owner, repository, "
        "workflow file name.",
        "   - npm trusted publisher, once the package exists: https://www.npmjs.com/package/<name>/access, Trusted "
        "Publisher, GitHub Actions. Owner, repository, workflow file name.",
        "   - Cloudflare: an API token from https://dash.cloudflare.com/profile/api-tokens, saved as the repository "
        "secrets CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID at "
        "https://github.com/<owner>/<repo>/settings/secrets/actions.",
        "5. Run `apo release check` here until it shows the release you mean, then commit the recipe and the workflow.",
        "",
        "Done when `apo release check` passes here, the workflow is committed, and every step only the human can do "
        "is filed as an action request.",
        "",
        "The recipe format:",
        "",
        _recipe_example(),
    ])


def _open_setup_task(conn, project_id: int, repository_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, title FROM decision_requests WHERE project_id = ? AND repository_id = ? AND kind = 'task' "
        "AND status IN ('open', 'in_progress') AND title LIKE 'Set up releases for %' ORDER BY id DESC LIMIT 1",
        (project_id, repository_id)).fetchone()
    return dict(row) if row else None


def setup_task(conn, project_id: int, repository_id: int) -> int:
    """A task for an agent to write a folder's recipe and release workflow and file what
    only the human can do. One open at a time per folder."""
    folder = _folder(conn, project_id, repository_id)
    existing = _open_setup_task(conn, project_id, folder["id"])
    if existing:
        return existing["id"]
    return db.create_task(conn, project_id=project_id, title=f"Set up releases for {folder.get('label') or folder['name']}",
                          detail=_setup_brief(folder, detect(folder["local_path"])), repository_id=folder["id"])


def folder_releases(conn, project_id: int, folders: list[dict]) -> list[dict]:
    """Each git repository among the project's folders, once: its version now if it has
    a recipe, its latest release, and any open task setting releases up."""
    seen: set[str] = set()
    latest = db.list_releases(conn, project_id, limit=20)
    found = []
    for folder in folders:
        root = db.git_root(folder["local_path"])
        if root is None or os.path.realpath(root) in seen:
            continue
        seen.add(os.path.realpath(root))
        entry = {"folder": folder, "has_recipe": False, "current": None, "error": None, "recipe_branch": None,
                 "last": next((r for r in latest if r["repository_id"] == folder["id"]), None),
                 "setup": _open_setup_task(conn, project_id, folder["id"])}
        try:
            recipe = release.load_recipe(folder["local_path"])
            if recipe is not None:
                entry["has_recipe"] = True
                entry["current"] = release.current_version(recipe, folder["local_path"])
            else:
                entry["recipe_branch"] = recipe_waiting(conn, project_id, folder["local_path"])
        except release.RecipeError as exc:
            entry["has_recipe"], entry["error"] = True, str(exc)
        found.append(entry)
    return found
