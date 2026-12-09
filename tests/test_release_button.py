"""The Release button: from a project's page, one press merges the branches you tick,
bumps the version, runs the tests, tags and pushes, then installs locally, all as the
repo's .apo/release.toml says. Everything before the push happens in a scratch
checkout, so a failed step leaves main as it was. The "origin" here is a bare repo on
disk, so nothing reaches the network."""
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apo import changelog, db, release, release_runner

RECIPE = '''
test = "echo running the tests; test -f ok.txt"

[version]
files = [{ path = "thing/__init__.py", pattern = '__version__ = "{version}"' }]
'''

LOCAL_INSTALL = '''
[[targets]]
kind = "local-install"
package = "thing"
venv = "~/thing-venv"
restart_dashboard = true
'''

FAKE_PIP = '''#!/bin/sh
version="${2##*@v}"
dir="$(dirname "$0")/../lib/python3.12/site-packages/thing-$version.dist-info"
mkdir -p "$dir"
printf 'Name: thing\\nVersion: %s\\n' "$version" > "$dir/METADATA"
echo "Successfully installed thing-$version"
'''


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "Claude")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "c@x")
    changelog._branch_cache.clear()


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, message, **files):
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if content is None:
            target.unlink()
        else:
            target.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _branch(repo, name, **files):
    worktree = repo.parent / f"wt-{name}"
    _git(repo, "worktree", "add", "-q", "-b", name, str(worktree), "main")
    _commit(worktree, f"Work on {name}", **files)
    return worktree


@pytest.fixture
def world(db_path, tmp_path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    repo = tmp_path / "thing"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "remote", "add", "origin", str(origin))
    _commit(repo, "Start", **{".apo/release.toml": RECIPE, "thing/__init__.py": '__version__ = "0.1.0"\n', "ok.txt": "ok\n"})
    _git(repo, "tag", "-a", "v0.1.0", "-m", "0.1.0")
    _git(repo, "push", "-q", "origin", "main", "v0.1.0")
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "thing")
    folder = db.ensure_repository_for_project(conn, project["id"], str(repo))
    widget = db.create_task(conn, project_id=project["id"], title="Add the widget")
    _commit(repo, f"Add the widget (#{widget})", **{"widget.txt": "w\n"})
    return {"repo": repo, "origin": origin, "project": project["id"], "folder": folder, "widget": widget}


def _release(world, **kw):
    conn = db.get_connection()
    release_id = release_runner.create(conn, world["project"], world["folder"], **kw)
    release_runner.run(release_id)
    return db.get_release(db.get_connection(), release_id)


def _step(row, key):
    return next(s for s in row["steps"] if s["key"] == key)


def _tag_exists(path, tag):
    return subprocess.run(["git", "-C", str(path), "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
                          capture_output=True).returncode == 0


def test_a_release_bumps_tests_tags_and_pushes(world):
    row = _release(world)

    assert row["status"] == "done", row["error"]
    assert (row["previous_version"], row["version"], row["tag"]) == ("0.1.0", "0.1.1", "v0.1.1")
    assert _step(row, "test")["status"] == "done" and "running the tests" in row["log"]
    repo, origin = world["repo"], world["origin"]
    assert (repo / "thing" / "__init__.py").read_text() == '__version__ = "0.1.1"\n'
    assert _git(origin, "rev-parse", "main") == _git(repo, "rev-parse", "main") == _git(repo, "rev-parse", "v0.1.1^{commit}")
    message = _git(repo, "log", "-1", "--format=%B", "main")
    assert message.startswith("Release 0.1.1") and f"Add the widget (#{world['widget']})" in message
    assert _git(origin, "for-each-ref", "--format=%(contents:subject)", "refs/tags/v0.1.1") == "0.1.1"
    assert len(changelog.worktrees(str(repo))) == 1


def test_failing_tests_leave_everything_as_it_was(world):
    _commit(world["repo"], "Break it", **{"ok.txt": None})
    before = _git(world["repo"], "rev-parse", "main")

    row = _release(world)

    assert row["status"] == "failed" and _step(row, "test")["status"] == "failed"
    assert "tests failed" in row["error"] and "running the tests" in row["log"]
    assert _git(world["repo"], "rev-parse", "main") == before
    assert '"0.1.0"' in (world["repo"] / "thing" / "__init__.py").read_text()
    assert not _tag_exists(world["repo"], "v0.1.1") and not _tag_exists(world["origin"], "v0.1.1")
    assert len(changelog.worktrees(str(world["repo"]))) == 1


def test_uncommitted_changes_stop_it_before_anything_runs(world):
    (world["repo"] / "widget.txt").write_text("changed\n")

    row = _release(world)

    assert row["status"] == "failed" and _step(row, "check")["status"] == "failed"
    assert "uncommitted" in row["error"]
    assert _step(row, "test")["status"] == "pending"


def test_main_behind_origin_stops_it(world, tmp_path):
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(world["origin"]), str(other))
    _commit(other, "Someone else's work", **{"theirs.txt": "t\n"})
    _git(other, "push", "-q", "origin", "main")

    row = _release(world)

    assert row["status"] == "failed" and _step(row, "check")["status"] == "failed"
    assert "origin/main" in row["error"] and "pull" in row["error"]


def test_a_tag_that_already_exists_stops_it(world):
    _git(world["repo"], "tag", "v0.1.1")

    row = _release(world)

    assert row["status"] == "failed" and "v0.1.1" in row["error"]


def test_ticked_branches_are_merged_into_the_release(world):
    _branch(world["repo"], "feature", **{"feature.txt": "f\n"})

    row = _release(world, branches=["feature"])

    assert row["status"] == "done", row["error"]
    assert _step(row, "merge")["status"] == "done"
    assert (world["repo"] / "feature.txt").exists()
    assert "feature.txt" in _git(world["origin"], "ls-tree", "--name-only", "main")


def test_a_branch_that_conflicts_stops_it_and_main_is_untouched(world):
    _branch(world["repo"], "clash", **{"widget.txt": "theirs\n"})
    _commit(world["repo"], "Ours", **{"widget.txt": "ours\n"})
    before = _git(world["repo"], "rev-parse", "main")

    row = _release(world, branches=["clash"])

    assert row["status"] == "failed" and _step(row, "merge")["status"] == "failed"
    assert "widget.txt" in row["error"]
    assert _git(world["repo"], "rev-parse", "main") == before


def test_a_local_install_installs_the_tag_then_restarts_the_dashboard(world, monkeypatch):
    restarted = []
    monkeypatch.setattr(release_runner, "_restart_dashboard", lambda venv: restarted.append(venv))
    pip = Path.home() / "thing-venv" / "bin" / "pip"
    pip.parent.mkdir(parents=True)
    pip.write_text(FAKE_PIP)
    pip.chmod(pip.stat().st_mode | stat.S_IEXEC)
    _commit(world["repo"], "Install locally", **{".apo/release.toml": RECIPE + LOCAL_INSTALL})

    row = _release(world)

    assert row["status"] == "done", row["error"]
    target = release.load_recipe(world["repo"]).targets[0]
    assert release.installed_version(target) == "0.1.1"
    assert _step(row, "install")["status"] == "done"
    assert restarted == [Path.home() / "thing-venv"]


def test_what_ships_is_the_items_and_commits_since_the_last_tag(world):
    page = release_runner.release_page(db.get_connection(), world["project"], world["folder"])

    assert page["shipping"]["since"] == "v0.1.0"
    assert [i["id"] for i in page["shipping"]["items"]] == [world["widget"]]
    assert [c["subject"] for c in page["shipping"]["commits"]] == [f"Add the widget (#{world['widget']})"]
    assert page["notes"] == f"- Add the widget (#{world['widget']})"
    assert page["plan"]["next"] == "0.1.1" and page["parts"] == {"patch": "0.1.1", "minor": "0.2.0", "major": "1.0.0"}
    assert page["problems"] == []


def test_a_preview_never_releases(world, monkeypatch):
    monkeypatch.setenv("APO_PREVIEW", "1")

    with pytest.raises(release_runner.ReleaseError, match="preview"):
        release_runner.create(db.get_connection(), world["project"], world["folder"])


def test_one_folder_releases_one_at_a_time(world):
    conn = db.get_connection()
    release_runner.create(conn, world["project"], world["folder"])

    with pytest.raises(release_runner.ReleaseError, match="running"):
        release_runner.create(conn, world["project"], world["folder"])


def test_a_release_cut_off_by_a_restart_says_so(world):
    conn = db.get_connection()
    release_id = release_runner.create(conn, world["project"], world["folder"])

    db.interrupt_running_releases(conn)

    row = db.get_release(conn, release_id)
    assert row["status"] == "interrupted" and "stopped" in row["error"]


@pytest.fixture
def client(db_path):
    from apo.web import app

    return TestClient(app.app)


def test_the_project_page_offers_a_release(client, world):
    html = client.get(f"/projects/{world['project']}").text

    section = re.search(r'<section[^>]*id="shipping".*?</section>', html, re.S).group(0)
    assert "0.1.0" in section and f'href="/projects/{world["project"]}/release?folder={world["folder"]}"' in section


def test_a_project_without_a_recipe_has_no_release_section(client, world):
    _commit(world["repo"], "No recipe", **{".apo/release.toml": None})

    assert 'id="release"' not in client.get(f"/projects/{world['project']}").text


def test_the_release_page_shows_what_would_happen(client, world):
    _branch(world["repo"], "feature", **{"feature.txt": "f\n"})

    html = client.get(f"/projects/{world['project']}/release?folder={world['folder']}").text

    assert "0.1.0" in html and "0.1.1" in html and "Add the widget" in html
    assert "echo running the tests; test -f ok.txt" in html
    assert re.search(r'<input type="checkbox" name="branches" value="feature"', html)
    assert re.search(r'<button type="submit"[^>]*>Release 0.1.1</button>', html)
    assert "0.2.0" in client.get(f"/projects/{world['project']}/release?folder={world['folder']}&part=minor").text


def test_the_release_page_holds_the_button_while_the_checkout_is_dirty(client, world):
    (world["repo"] / "widget.txt").write_text("changed\n")

    html = client.get(f"/projects/{world['project']}/release?folder={world['folder']}").text

    assert "uncommitted" in html
    assert re.search(r'<button type="submit"[^>]*disabled[^>]*>Release 0.1.1</button>', html)


def test_pressing_release_runs_it_and_shows_how_it_went(client, world, monkeypatch):
    monkeypatch.setattr(release_runner, "start", release_runner.run)

    response = client.post(f"/projects/{world['project']}/release",
                           data={"folder": world["folder"], "part": "patch", "notes": "- Add the widget"},
                           follow_redirects=False)

    assert response.status_code == 303
    page = client.get(response.headers["location"]).text
    assert "Released 0.1.1" in page and "v0.1.1" in page and "data-live-poll" not in page
    assert _git(world["repo"], "log", "-1", "--format=%B", "main").strip() == "Release 0.1.1\n\n- Add the widget"


def test_a_running_release_page_refreshes_quickly(client, world):
    release_id = release_runner.create(db.get_connection(), world["project"], world["folder"])

    html = client.get(f"/releases/{release_id}").text

    assert "data-live-poll" in html and "Running" in html


def test_a_failed_release_page_shows_why_and_the_output(client, world):
    _commit(world["repo"], "Break it", **{"ok.txt": None})
    row = _release(world)

    html = client.get(f"/releases/{row['id']}").text

    assert "tests failed" in html and "running the tests" in html


CI_RECIPE = RECIPE + '''
[ci]
workflow = "release.yml"

[[targets]]
kind = "pypi"
package = "thing"
'''

RUN_URL = "https://github.com/acme/thing/actions/runs/7"


class FakeGitHub:
    """Answers the `gh api` calls a release makes: the tag's run appears on the second
    ask, then finishes with conclusion."""

    def __init__(self, conclusion="success", jobs=("test", "publish")):
        self.conclusion, self.jobs, self.asked = conclusion, jobs, []

    def __call__(self, path, endpoint):
        import json
        self.asked.append(endpoint)
        if "/workflows/" in endpoint:
            runs = [] if sum("/workflows/" in e for e in self.asked) == 1 else [
                {"id": 7, "status": "queued", "conclusion": None, "html_url": RUN_URL}]
            return json.dumps({"workflow_runs": runs})
        if endpoint.endswith("/jobs"):
            failing = self.conclusion != "success"
            return json.dumps({"jobs": [
                {"id": 70 + i, "name": name, "status": "completed",
                 "conclusion": "failure" if failing and i == 0 else "success"} for i, name in enumerate(self.jobs)]})
        if endpoint.endswith("/logs"):
            return "boom: the build broke\n"
        return json.dumps({"id": 7, "status": "completed", "conclusion": self.conclusion, "html_url": RUN_URL})


@pytest.fixture
def ci(world, monkeypatch):
    for name in ("CI_POLL_SECONDS", "VERIFY_POLL_SECONDS"):
        monkeypatch.setattr(release_runner, name, 0)
    github = FakeGitHub()
    monkeypatch.setattr(release_runner, "_gh_api", github)
    landed = {"asks": 0}

    def pypi(check, repo_path=None):
        landed["asks"] += 1
        ok = landed["asks"] > 1
        return release_runner.verify.Result(ok, f"{check['url']} returned {200 if ok else 404}")
    monkeypatch.setattr(release_runner.verify, "run_check", pypi)
    _commit(world["repo"], "Publish from CI", **{".apo/release.toml": CI_RECIPE})
    return github


def test_a_release_follows_its_workflow_then_confirms_the_version_landed(world, ci):
    row = _release(world)

    assert row["status"] == "done", row["error"]
    assert [s["key"] for s in row["steps"]][-2:] == ["ci", "verify"]
    assert _step(row, "ci")["detail"] == "test passed, publish passed" and _step(row, "ci")["url"] == RUN_URL
    assert "/workflows/release.yml/runs?branch=v0.1.1" in ci.asked[0]
    assert _step(row, "verify")["detail"] == "PyPI: thing has 0.1.1"


def test_a_failed_workflow_stops_the_release_with_its_log(world, ci):
    ci.conclusion = "failure"

    row = _release(world)

    assert row["status"] == "failed" and _step(row, "ci")["status"] == "failed"
    assert "failed in test" in row["error"] and "v0.1.1 is pushed" in row["error"]
    assert "boom: the build broke" in row["log"]
    assert _step(row, "verify")["status"] == "pending"


def test_without_gh_the_workflow_is_skipped_but_the_version_is_still_confirmed(world, ci, monkeypatch):
    monkeypatch.setattr(release_runner, "_gh_api", lambda path, endpoint: None)

    row = _release(world)

    assert row["status"] == "done", row["error"]
    assert _step(row, "ci")["status"] == "skipped" and _step(row, "verify")["status"] == "done"


def test_a_version_that_never_lands_stops_after_the_wait(world, ci, monkeypatch):
    monkeypatch.setattr(release_runner, "VERIFY_TIMEOUT", 0)
    monkeypatch.setattr(release_runner.verify, "run_check",
                        lambda check, repo_path=None: release_runner.verify.Result(False, "returned 404, expected 200"))

    row = _release(world)

    assert row["status"] == "failed" and _step(row, "verify")["status"] == "failed"
    assert "PyPI: thing: returned 404" in row["error"]


def test_retry_picks_up_after_the_push(world, ci):
    ci.conclusion = "failure"
    row = _release(world)
    pushed = _git(world["origin"], "rev-parse", "main")
    ci.conclusion = "success"

    conn = db.get_connection()
    release_runner.retry(conn, row["id"])
    release_runner.run(row["id"])

    again = db.get_release(conn, row["id"])
    assert again["status"] == "done", again["error"]
    assert _step(again, "ci")["status"] == "done" and _step(again, "verify")["status"] == "done"
    assert _git(world["origin"], "rev-parse", "main") == pushed
    assert _git(world["repo"], "tag", "--list", "v0.1.*").split() == ["v0.1.0", "v0.1.1"]


def test_retry_before_the_push_means_release_again(world):
    _commit(world["repo"], "Break it", **{"ok.txt": None})
    row = _release(world)

    with pytest.raises(release_runner.ReleaseError, match="release again"):
        release_runner.retry(db.get_connection(), row["id"])


def test_handing_a_failed_release_to_an_agent_files_one_task_with_what_it_needs(world):
    _commit(world["repo"], "Break it", **{"ok.txt": None})
    row = _release(world)
    conn = db.get_connection()

    task_id = release_runner.hand_off(conn, row["id"])

    task = db.get_decision_request(conn, task_id)
    assert task["kind"] == "task" and task["project_id"] == world["project"]
    assert task["title"] == "Fix release 0.1.1: run the tests failed"
    assert "tests failed" in task["question"] and "running the tests" in task["question"]
    assert "Nothing was pushed" in task["question"]
    assert release_runner.hand_off(conn, row["id"]) == task_id
    assert db.get_release(conn, row["id"])["task_id"] == task_id


def test_a_release_stopped_after_the_push_offers_retry_and_hand_off(client, world, ci):
    ci.conclusion = "failure"
    row = _release(world)

    html = client.get(f"/releases/{row['id']}").text

    assert f'action="/releases/{row["id"]}/retry"' in html and f'action="/releases/{row["id"]}/hand-off"' in html
    assert f'href="{RUN_URL}"' in html


def test_a_release_stopped_before_the_push_offers_releasing_again(client, world):
    _commit(world["repo"], "Break it", **{"ok.txt": None})
    row = _release(world)

    html = client.get(f"/releases/{row['id']}").text

    assert "/retry" not in html and "Release again" in html
    response = client.post(f"/releases/{row['id']}/hand-off", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/decisions/")


NPM_RECIPE = '''
test = "echo running the tests; test -f ok.txt"

[version]
files = [
  { path = "thing/__init__.py", pattern = '__version__ = "{version}"' },
  { path = "package.json", pattern = '"version": "{version}"' },
]

[[targets]]
kind = "npm"
package = "thing"
publish = "local"
access = "public"
'''

FAKE_NPM = '''#!/bin/sh
echo "$@" >> "$FAKE_NPM_LOG"
case "$1" in
  ci|install) echo "added 1 package"; exit 0 ;;
  whoami)
    if [ -f "$FAKE_NPM_SIGNED_IN" ]; then echo "demo"; exit 0; fi
    echo "npm error code E401" >&2
    echo "npm error 401 Unauthorized - GET https://registry.npmjs.org/-/whoami" >&2
    echo "npm error A complete log of this run can be found in: /tmp/npm-debug.log" >&2
    exit 1 ;;
  login)
    echo "Login at:"
    echo "https://www.npmjs.com/login?next=/login/cli/xyz-789"
    if [ "$npm_config_browser" = "false" ]; then
      echo "npm error Exit handler never called!" >&2
      exit 1
    fi
    i=0
    while [ ! -f "$FAKE_NPM_APPROVED" ]; do
      i=$((i + 1)); [ $i -gt 600 ] && exit 1
      sleep 0.05
    done
    touch "$FAKE_NPM_SIGNED_IN"
    echo "Logged in on https://registry.npmjs.org/."
    exit 0 ;;
  publish)
    echo "npm notice Publishing to https://registry.npmjs.org/ with tag latest"
    if [ ! -t 0 ] || [ ! -t 1 ]; then
      echo "npm error code EOTP" >&2
      echo "npm error This operation requires a one-time password from your authenticator." >&2
      exit 1
    fi
    if [ -n "$FAKE_NPM_CLASSIC_OTP" ]; then
      echo "This operation requires a one-time password."
      printf "Enter OTP: "
      read otp
      exit 1
    fi
    if [ "$FAKE_NPM_FAIL" = "404" ]; then
      echo "npm error code E404" >&2
      echo "npm error 404 Not Found - PUT https://registry.npmjs.org/thing - Not found" >&2
      echo "npm error 404" >&2
      echo "npm error 404  'thing@0.1.1' is not in this registry." >&2
      echo "npm error A complete log of this run can be found in: /tmp/npm-debug.log" >&2
      exit 1
    fi
    if [ -n "$FAKE_NPM_FAIL" ]; then
      echo "npm ERR! code E403" >&2
      echo "npm ERR! 403 Forbidden - You cannot publish over the previously published versions" >&2
      echo "npm ERR! A complete log of this run can be found in: /tmp/npm-debug.log" >&2
      exit 1
    fi
    echo "Authenticate your account at:"
    echo "https://www.npmjs.com/auth/cli/abc-123"
    if [ "$npm_config_browser" = "false" ]; then
      echo "npm error Exit handler never called!" >&2
      exit 1
    fi
    i=0
    while [ ! -f "$FAKE_NPM_APPROVED" ]; do
      i=$((i + 1)); [ $i -gt 600 ] && exit 1
      sleep 0.05
    done
    echo "+ thing@$(sed -n 's/.*"version": "\\(.*\\)".*/\\1/p' package.json)"
    exit 0 ;;
esac
'''


@pytest.fixture
def npm(world, monkeypatch, tmp_path):
    fake = tmp_path / "bin" / "npm"
    fake.parent.mkdir()
    fake.write_text(FAKE_NPM)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    approved, log, signed_in = tmp_path / "approved", tmp_path / "npm.log", tmp_path / "signed-in"
    signed_in.write_text("yes")
    monkeypatch.setenv("FAKE_NPM_SIGNED_IN", str(signed_in))
    monkeypatch.setenv("APO_NPM_BIN", str(fake))
    monkeypatch.setenv("FAKE_NPM_APPROVED", str(approved))
    monkeypatch.setenv("FAKE_NPM_LOG", str(log))
    monkeypatch.setattr(release_runner, "VERIFY_POLL_SECONDS", 0)
    monkeypatch.setattr(release_runner.verify, "run_check",
                        lambda check, repo_path=None: release_runner.verify.Result(True, "returned 200"))
    _commit(world["repo"], "Publish to npm", **{".apo/release.toml": NPM_RECIPE,
                                                 "package.json": '{\n  "name": "thing",\n  "version": "0.1.0"\n}\n'})
    return {"approve": lambda: approved.write_text("yes"), "log": log, "sign_out": signed_in.unlink}


def _waiting_for_signin(release_id, seconds=20):
    import time
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        row = db.get_release(db.get_connection(), release_id)
        step = next((s for s in row["steps"] if s["key"] == "publish"), None)
        if step and step.get("signin") or row["status"] != "running":
            return row, step
        time.sleep(0.05)
    raise AssertionError("the publish never asked for a sign-in")


def test_a_local_npm_publish_waits_for_your_security_key_then_publishes(client, world, npm):
    import threading
    conn = db.get_connection()
    release_id = release_runner.create(conn, world["project"], world["folder"])
    worker = threading.Thread(target=release_runner.run, args=(release_id,))
    worker.start()

    row, step = _waiting_for_signin(release_id)

    assert row["status"] == "running", row["error"]
    assert step["signin"] == "https://www.npmjs.com/auth/cli/abc-123" and step["status"] == "running"
    page = client.get(f"/releases/{release_id}").text
    assert re.search(r'<a [^>]*href="https://www.npmjs.com/auth/cli/abc-123"[^>]*target="_blank"[^>]*>[^<]*'
                     r'(<svg.*?</svg>)?Confirm with your security key', page, re.S)
    assert [n["href"] for n in client.get("/api/notify").json()["notify"]] == [f"/releases/{release_id}"]
    assert client.get("/api/notify").json()["notify"] == []

    npm["approve"]()
    worker.join(30)

    row = db.get_release(conn, release_id)
    assert row["status"] == "done", row["error"]
    assert _step(row, "publish")["detail"] == "Published thing@0.1.1 to npm" and not _step(row, "publish").get("signin")
    assert _step(row, "verify")["status"] == "done"
    calls = npm["log"].read_text().splitlines()
    assert calls == ["whoami", "install", "publish --auth-type=web --access public"]


def test_nobody_confirming_stops_the_publish_and_retry_asks_again(world, npm, monkeypatch):
    monkeypatch.setattr(release_runner, "SIGNIN_TIMEOUT", 0.5)

    row = _release(world)

    assert row["status"] == "failed" and _step(row, "publish")["status"] == "failed"
    assert "Nobody confirmed" in row["error"]
    npm["approve"]()
    conn = db.get_connection()
    release_runner.retry(conn, row["id"])
    release_runner.run(row["id"])
    assert db.get_release(conn, row["id"])["status"] == "done"


def test_a_publish_npm_refuses_stops_with_npms_reason(world, npm, monkeypatch):
    monkeypatch.setenv("FAKE_NPM_FAIL", "1")

    row = _release(world)

    assert row["status"] == "failed" and _step(row, "publish")["status"] == "failed"
    assert "403 Forbidden" in row["error"] and "pushed" in row["error"]


def test_the_release_page_says_npm_will_ask_for_your_security_key(client, world, npm):
    html = client.get(f"/projects/{world['project']}/release?folder={world['folder']}").text

    assert "Publishes thing to npm from here" in html and "security key" in html


@pytest.fixture
def unreleased(world):
    """The world's folder without a recipe, but with what a setup agent would look at."""
    _commit(world["repo"], "No recipe yet", **{
        ".apo/release.toml": None,
        "pyproject.toml": '[project]\nname = "getthing"\nversion = "0.1.0"\n',
        "package.json": '{\n  "name": "@acme/thing",\n  "version": "0.1.0"\n}\n',
        "wrangler.toml": 'name = "thing-site"\n',
        ".github/workflows/ci.yml": "on: push\n",
    })
    return world


def test_what_a_folder_ships_is_read_from_its_files(unreleased):
    found = release_runner.detect(str(unreleased["repo"]))

    assert found["pypi"] == "getthing" and found["npm"] == "@acme/thing" and found["cloudflare"] == "thing-site"
    assert found["workflows"] == ["ci.yml"]


def test_setting_up_releases_files_one_task_an_agent_can_start_cold(unreleased):
    conn = db.get_connection()

    task_id = release_runner.setup_task(conn, unreleased["project"], unreleased["folder"])

    task = db.get_decision_request(conn, task_id)
    assert task["kind"] == "task" and task["repository_id"] == unreleased["folder"]
    assert task["title"] == "Set up releases for thing"
    brief = task["question"]
    for needed in ("getthing", "@acme/thing", "thing-site", "ci.yml", ".apo/release.toml", "apo release check",
                   "id-token: write", "create_action_request", 'publish = "local"', "[[targets]]",
                   "https://pypi.org/manage/", "CLOUDFLARE_API_TOKEN"):
        assert needed in brief, needed
    assert release_runner.setup_task(conn, unreleased["project"], unreleased["folder"]) == task_id


def test_a_finished_setup_task_doesnt_stop_a_new_one(unreleased):
    conn = db.get_connection()
    first = release_runner.setup_task(conn, unreleased["project"], unreleased["folder"])
    db.complete_task(conn, first, note="Done")

    assert release_runner.setup_task(conn, unreleased["project"], unreleased["folder"]) != first


def test_the_release_page_without_a_recipe_offers_to_set_it_up(client, unreleased):
    url = f"/projects/{unreleased['project']}/release?folder={unreleased['folder']}"

    html = client.get(url).text
    assert f'action="/projects/{unreleased["project"]}/release/setup"' in html and "Set up releases" in html

    response = client.post(f"/projects/{unreleased['project']}/release/setup", data={"folder": unreleased["folder"]},
                           follow_redirects=False)
    assert response.status_code == 303
    task_id = int(response.headers["location"].rsplit("/", 1)[1])
    html = client.get(url).text
    assert f'href="/decisions/{task_id}"' in html and "/release/setup" not in html


def test_project_settings_list_each_folders_releases(client, world, unreleased):
    html = client.get(f"/projects/{world['project']}/settings").text

    section = re.search(r'<section[^>]*id="releases".*?</section>', html, re.S).group(0)
    assert "Set up releases" in section


def test_project_settings_link_a_folder_with_a_recipe_to_its_release_page(client, world):
    html = client.get(f"/projects/{world['project']}/settings").text

    section = re.search(r'<section[^>]*id="releases".*?</section>', html, re.S).group(0)
    assert "0.1.0" in section and f'href="/projects/{world["project"]}/release?folder={world["folder"]}"' in section


def test_a_preview_never_retries_a_release(world, ci, monkeypatch):
    ci.conclusion = "failure"
    row = _release(world)
    monkeypatch.setenv("APO_PREVIEW", "1")

    with pytest.raises(release_runner.ReleaseError, match="preview"):
        release_runner.retry(db.get_connection(), row["id"])
    assert db.get_release(db.get_connection(), row["id"])["status"] == "failed"


def test_branches_to_merge_start_unticked_and_carry_their_line_for_the_notes(client, world):
    _branch(world["repo"], "feature", **{"feature.txt": "f\n"})
    conn = db.get_connection()
    task = db.create_task(conn, project_id=world["project"], title="The feature", detail="d", repository_id=world["folder"])
    db.complete_task(conn, task, note="Done", branch="feature")

    html = client.get(f"/projects/{world['project']}/release?folder={world['folder']}").text

    box = re.search(r'<input type="checkbox" name="branches" value="feature"[^>]*>', html).group(0)
    assert "checked" not in box
    assert f'data-note="- The feature (#{task})"' in box
    notes = re.search(r'<textarea[^>]*id="release-notes"[^>]*>(.*?)</textarea>', html, re.S).group(1)
    assert f"(#{task})" not in notes


def test_a_recipe_waiting_on_a_branch_is_merged_not_set_up_again(client, unreleased):
    _branch(unreleased["repo"], "set-up-releases", **{".apo/release.toml": RECIPE})
    project, folder = unreleased["project"], unreleased["folder"]
    page = f"/projects/{project}/release?folder={folder}"

    html = client.get(page).text
    assert "/release/setup" not in html
    form = re.search(rf'<form method="post" action="/projects/{project}/branches/merge".*?</form>', html, re.S).group(0)
    assert 'value="set-up-releases"' in form and f'value="{folder}"' in form
    settings = client.get(f"/projects/{project}/settings").text
    section = re.search(r'<section[^>]*id="releases".*?</section>', settings, re.S).group(0)
    assert "/release/setup" not in section and "set-up-releases" in section

    response = client.post(f"/projects/{project}/branches/merge",
                           data={"repository": folder, "branch": "set-up-releases", "next": page}, follow_redirects=False)
    assert response.status_code == 303
    assert re.search(r'<button type="submit"[^>]*>Release 0.1.1</button>', client.get(page).text)


def test_a_merge_that_fails_from_the_release_page_says_why(client, unreleased):
    _branch(unreleased["repo"], "set-up-releases", **{".apo/release.toml": RECIPE})
    (unreleased["repo"] / "dirty.txt").write_text("uncommitted\n")
    _git(unreleased["repo"], "add", "dirty.txt")
    page = f"/projects/{unreleased['project']}/release?folder={unreleased['folder']}"

    response = client.post(f"/projects/{unreleased['project']}/branches/merge",
                           data={"repository": unreleased["folder"], "branch": "set-up-releases", "next": page})

    assert response.status_code == 200 and 'class="delivery tone-danger"' in response.text


@pytest.mark.parametrize("tag, shown", [("v0.1.1", False), ("release-0.1.1", True)])
def test_a_release_names_its_tag_only_when_it_isnt_just_the_version(client, world, tag, shown):
    conn = db.get_connection()
    release_id = db.create_release(conn, world["project"], world["folder"], "patch", "0.1.0", "0.1.1", tag, [])

    hint = re.search(r'<span class="hint">(.*?)</span>', client.get(f"/releases/{release_id}").text, re.S).group(1)

    assert "0.1.0 → 0.1.1" in hint
    assert (tag in hint) is shown


def test_a_local_tag_that_differs_from_origins_doesnt_stop_a_release(world):
    """Fetching every tag made git refuse ("would clobber existing tag"), which stopped
    the release over a tag it never touches."""
    _commit(world["repo"], "Second", **{"two.txt": "2\n"})
    _git(world["repo"], "push", "-q", "origin", "main")
    _git(world["repo"], "tag", "old")
    _git(world["repo"], "push", "-q", "origin", "old")
    _git(world["repo"], "tag", "-f", "old", "HEAD~1")

    row = _release(world)

    assert row["status"] == "done", row["error"]


def test_a_tag_already_on_origin_stops_the_check(world):
    _git(world["repo"], "push", "-q", "origin", "HEAD:refs/tags/v0.1.1")

    row = _release(world)

    assert row["status"] == "failed" and _step(row, "check")["status"] == "failed"
    assert "v0.1.1 is already on origin" in row["error"]


def test_a_failed_fetch_says_everything_git_said_and_logs_the_command(world):
    _git(world["repo"], "remote", "set-url", "origin", str(world["repo"].parent / "nowhere.git"))

    row = _release(world)

    assert row["status"] == "failed"
    assert "does not appear to be a git repository" in row["error"]
    assert "Could not read from remote repository" in row["error"]
    assert "$ git fetch origin main" in row["log"] and "(exit 128)" in row["log"]


def test_a_command_that_fails_silently_says_so_with_its_exit_code():
    out = subprocess.CompletedProcess(["git", "-C", "/x", "fetch", "origin", "main"], 1, "", "")

    assert release_runner._reason(out) == "git fetch origin main exited with 1 and printed nothing"


def test_a_failed_push_shows_git_s_reason_and_its_command(world):
    _git(world["origin"], "config", "receive.denyCurrentBranch", "refuse")
    hook = world["origin"] / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'rejected by the demo hook' >&2\nexit 1\n")
    hook.chmod(0o755)

    row = _release(world)

    assert row["status"] == "failed" and _step(row, "push")["status"] == "failed"
    assert "rejected by the demo hook" in row["error"]
    assert "$ git push --atomic origin" in row["log"]


def test_a_failed_release_shows_its_error_with_line_breaks(client, world):
    _git(world["repo"], "remote", "set-url", "origin", str(world["repo"].parent / "nowhere.git"))
    row = _release(world)

    html = client.get(f"/releases/{row['id']}").text

    assert re.search(r'<p class="delivery tone-danger release-error">', html)
    css = (Path(release_runner.__file__).parent / "web" / "static" / "app.css").read_text()
    assert re.search(r"\.release-error\s*\{[^}]*white-space:\s*pre-line", css)


def test_a_publish_signs_in_to_npm_first_when_it_isnt(client, world, npm):
    import threading
    npm["sign_out"]()
    conn = db.get_connection()
    release_id = release_runner.create(conn, world["project"], world["folder"])
    worker = threading.Thread(target=release_runner.run, args=(release_id,))
    worker.start()

    row, step = _waiting_for_signin(release_id)

    assert step["signin"] == "https://www.npmjs.com/login?next=/login/cli/xyz-789", row["error"]
    assert "Sign in to npm" in client.get(f"/releases/{release_id}").text
    assert release_runner.signins_due(conn)[0]["title"].startswith("Sign in to npm")
    npm["approve"]()
    worker.join(30)
    row = db.get_release(conn, release_id)
    assert row["status"] == "done", row["error"]
    assert npm["log"].read_text().splitlines()[:2] == ["whoami", "login --auth-type=web"]


@pytest.mark.parametrize("fail, says", [
    ("1", "403 Forbidden - You cannot publish over the previously published versions"),
    ("404", "404 Not Found - PUT https://registry.npmjs.org/thing"),
])
def test_a_failed_npm_publish_says_npms_error_not_where_its_log_is(world, npm, monkeypatch, fail, says):
    monkeypatch.setenv("FAKE_NPM_FAIL", fail)

    row = _release(world)

    assert row["status"] == "failed" and says in row["error"]
    assert "A complete log" not in row["error"]


def test_an_npm_404_on_publish_says_what_it_usually_means(world, npm, monkeypatch):
    monkeypatch.setenv("FAKE_NPM_FAIL", "404")

    row = _release(world)

    assert "isn't allowed to publish thing" in row["error"] and "npm whoami" in row["error"]


def test_npm_publishes_in_a_terminal_so_it_offers_the_browser_link_instead_of_failing_for_an_otp(world, npm):
    """Without a terminal, npm fails with EOTP rather than print the link to confirm in."""
    import threading
    conn = db.get_connection()
    release_id = release_runner.create(conn, world["project"], world["folder"])
    worker = threading.Thread(target=release_runner.run, args=(release_id,))
    worker.start()

    row, step = _waiting_for_signin(release_id)

    assert step and step.get("signin") == "https://www.npmjs.com/auth/cli/abc-123", row["error"]
    npm["approve"]()
    worker.join(30)
    row = db.get_release(conn, release_id)
    assert row["status"] == "done", row["error"]
    assert "\r" not in row["log"]


def test_npm_keeps_its_browser_prompt_which_is_what_keeps_it_waiting_for_you(world, npm):
    """npm waits between checks on a timer that doesn't hold Node open; with
    browser=false it drops the "Press ENTER" prompt that does, and exits at once with
    "Exit handler never called!" (as the fake does here)."""
    assert "npm_config_browser" not in release_runner._npm_env()


def test_an_npm_that_wants_an_authenticator_code_stops_and_says_so(world, npm, monkeypatch):
    monkeypatch.setenv("FAKE_NPM_CLASSIC_OTP", "1")

    row = _release(world)

    assert row["status"] == "failed" and _step(row, "publish")["status"] == "failed"
    assert "one-time password from an authenticator app" in row["error"]


def _failing(world):
    _commit(world["repo"], "Lose the file the tests need", **{"ok.txt": None})
    return _release(world)


def _now_row(html, key):
    match = re.search(rf'<article[^>]*data-key="{re.escape(key)}".*?</article>', html, re.S)
    return match.group(0) if match else None


def test_a_failed_release_notifies_you_once(world):
    row = _failing(world)
    conn = db.get_connection()

    due = release_runner.failures_due(conn)

    assert len(due) == 1 and due[0]["href"] == f"/releases/{row['id']}"
    assert "0.1.1" in due[0]["title"] and "failed" in due[0]["title"]
    assert "Run the tests" in due[0]["body"]
    assert release_runner.failures_due(conn) == []


def test_a_failure_from_before_the_last_hour_doesnt_notify(world):
    row = _failing(world)
    conn = db.get_connection()
    db.update_release(conn, row["id"], finished_at="2026-01-01T00:00:00+00:00")

    assert release_runner.failures_due(conn) == []


def test_the_notification_poll_includes_a_failed_release(client, world):
    row = _failing(world)

    hrefs = [n["href"] for n in client.get("/api/notify").json()["notify"]]

    assert f"/releases/{row['id']}" in hrefs


def test_a_release_that_failed_before_the_push_waits_on_now_to_be_released_again(client, world):
    row = _failing(world)

    item = _now_row(client.get("/").text, f"release:{row['id']}")

    assert item, "the failed release isn't on Now"
    assert "Release 0.1.1 failed" in item and "Run the tests" in item
    assert f'href="/projects/{world["project"]}/release?folder={world["folder"]}"' in item
    assert f'action="/releases/{row["id"]}/hand-off"' in item and f'action="/releases/{row["id"]}/dismiss"' in item
    assert f'action="/releases/{row["id"]}/retry"' not in item


def test_a_release_that_failed_after_the_push_offers_retry_on_now(client, world, npm, monkeypatch):
    monkeypatch.setenv("FAKE_NPM_FAIL", "1")
    row = _release(world)

    item = _now_row(client.get("/").text, f"release:{row['id']}")

    assert item and f'action="/releases/{row["id"]}/retry"' in item


def test_dismissing_a_failed_release_takes_it_off_now(client, world):
    row = _failing(world)

    resp = client.post(f"/releases/{row['id']}/dismiss", data={"next": "/"}, follow_redirects=False)

    assert resp.status_code == 303 and resp.headers["location"] == "/"
    assert _now_row(client.get("/").text, f"release:{row['id']}") is None


def test_a_newer_release_of_the_folder_takes_a_failed_one_off_now(client, world):
    failed = _failing(world)
    _commit(world["repo"], "Bring the file back", **{"ok.txt": "ok\n"})
    assert _release(world)["status"] == "done"

    assert _now_row(client.get("/").text, f"release:{failed['id']}") is None


def test_a_failed_release_handed_to_an_agent_leaves_now_to_its_task(client, world):
    row = _failing(world)
    release_runner.hand_off(db.get_connection(), row["id"])

    assert _now_row(client.get("/").text, f"release:{row['id']}") is None


def test_the_overview_says_a_release_failed(client, world):
    _failing(world)

    html = client.get(f"/projects/{world['project']}").text

    releasing = re.search(r'<section[^>]*id="shipping".*?</section>', html, re.S)
    assert releasing and "Failed" in releasing.group(0)


def test_a_retry_marks_where_it_starts_in_the_output(world, npm, monkeypatch):
    monkeypatch.setenv("FAKE_NPM_FAIL", "1")
    row = _release(world)
    monkeypatch.delenv("FAKE_NPM_FAIL")
    npm["approve"]()

    release_runner.retry(db.get_connection(), row["id"])
    release_runner.run(row["id"])
    row = db.get_release(db.get_connection(), row["id"])

    assert row["status"] == "done", row["error"]
    before, marker, after = row["log"].partition("── Retry from Publish to npm from here, ")
    assert marker and "npm ERR! 403" in before and "npm whoami" in after
