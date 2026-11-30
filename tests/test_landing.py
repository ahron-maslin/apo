"""Finished work lands without hunting for it: Now lists branches waiting to be merged
across projects, project rows count them, merging can clean up after itself, and what
an agent left for you becomes one of your items."""
import os
import re
import subprocess

import pytest
from fastapi.testclient import TestClient

from apo import changelog, db


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "Claude")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "c@x")
    changelog._branch_cache.clear()


@pytest.fixture
def client(db_path):
    from apo.web import app

    app._landing_cache.clear()
    return TestClient(app.app)


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "acme"
    path.mkdir()
    _git(path, "init", "-q", "-b", "master")
    (path / "notes.txt").write_text("one\n")
    _git(path, "add", "notes.txt")
    _git(path, "commit", "-q", "-m", "Initial")
    return path


def _branch(repo, name):
    worktree = repo.parent / f"wt-{name}"
    _git(repo, "worktree", "add", "-q", "-b", name, str(worktree), "master")
    (worktree / f"{name}.txt").write_text("new\n")
    _git(worktree, "add", f"{name}.txt")
    _git(worktree, "commit", "-q", "-m", f"Work on {name}")
    return worktree


@pytest.fixture
def acme(db_path, repo):
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")
    db.ensure_repository_for_project(conn, project["id"], str(repo))
    return project


def test_now_lists_finished_work_waiting_to_be_merged(client, acme, repo):
    _branch(repo, "checkout-flow")

    html = client.get("/").text

    lane = re.search(r'<section class="section now-lane lane-ready_to_land".*?</section>', html, re.S)
    assert lane and "checkout-flow" in lane.group(0)
    assert f'action="/projects/{acme["id"]}/branches/merge"' in lane.group(0)


def test_project_rows_count_branches_waiting_to_be_merged(client, acme, repo):
    _branch(repo, "checkout-flow")
    _branch(repo, "search")

    assert "2 to merge" in client.get("/projects").text


def test_merging_can_remove_the_worktree_and_delete_the_branch(client, acme, repo):
    worktree = _branch(repo, "checkout-flow")
    folder = db.project_repositories(db.get_connection(), acme["id"])[0]

    resp = client.post(f"/projects/{acme['id']}/branches/merge",
                       data={"repository": folder["id"], "branch": "checkout-flow", "clean_up": "1"},
                       follow_redirects=False)

    assert resp.status_code == 303 and "merged=" in resp.headers["location"]
    assert (repo / "checkout-flow.txt").exists()
    assert not worktree.exists()
    assert "checkout-flow" not in _git(repo, "branch", "--list")


def test_clean_up_leaves_a_worktree_with_changes_alone(repo):
    worktree = _branch(repo, "checkout-flow")
    assert changelog.merge_branch(str(repo), "checkout-flow")["ok"]
    (worktree / "scratch.txt").write_text("not committed\n")

    result = changelog.clean_up_branch(str(repo), "checkout-flow")

    assert worktree.exists() and "checkout-flow" in _git(repo, "branch", "--list")
    assert result["error"]


def _start_time(pid):
    return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[19]


def _ended_pid():
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def _merged_and_locked(repo, reason):
    worktree = _branch(repo, "checkout-flow")
    assert changelog.merge_branch(str(repo), "checkout-flow")["ok"]
    _git(repo, "worktree", "lock", "--reason", reason, str(worktree))
    return worktree


def test_clean_up_removes_a_worktree_whose_claude_session_has_ended(repo):
    worktree = _merged_and_locked(repo, f"claude agent agent-1 (pid {_ended_pid()} start 1)")

    result = changelog.clean_up_branch(str(repo), "checkout-flow")

    assert result["error"] is None and not worktree.exists()
    assert "checkout-flow" not in _git(repo, "branch", "--list")


def test_clean_up_keeps_a_worktree_a_live_claude_session_holds(repo):
    worktree = _merged_and_locked(repo, f"claude agent agent-1 (pid {os.getpid()} start {_start_time(os.getpid())})")

    result = changelog.clean_up_branch(str(repo), "checkout-flow")

    assert worktree.exists() and "checkout-flow" in _git(repo, "branch", "--list")
    assert "Claude Code session" in result["error"] and "fatal" not in result["error"]


def test_clean_up_removes_a_live_sessions_worktree_once_its_work_is_finished(repo):
    worktree = _merged_and_locked(repo, f"claude agent agent-1 (pid {os.getpid()} start {_start_time(os.getpid())})")

    result = changelog.clean_up_branch(str(repo), "checkout-flow", finished=True)

    assert result["error"] is None and not worktree.exists()
    assert "checkout-flow" not in _git(repo, "branch", "--list")


def test_finished_work_with_changes_left_in_its_worktree_stays_locked(repo):
    reason = f"claude agent agent-1 (pid {os.getpid()} start {_start_time(os.getpid())})"
    worktree = _merged_and_locked(repo, reason)
    (worktree / "scratch.txt").write_text("not committed\n")

    result = changelog.clean_up_branch(str(repo), "checkout-flow", finished=True)

    assert worktree.exists() and result["error"]
    assert f"locked {reason}" in _git(repo, "worktree", "list", "--porcelain")


def test_clean_up_keeps_a_worktree_locked_for_another_reason(repo):
    worktree = _merged_and_locked(repo, "on a USB drive")

    result = changelog.clean_up_branch(str(repo), "checkout-flow", finished=True)

    assert worktree.exists()
    assert "on a USB drive" in result["error"] and "fatal" not in result["error"]


def test_merging_an_items_finished_work_cleans_up_a_worktree_its_agent_still_holds(client, acme, repo):
    worktree = _branch(repo, "checkout-flow")
    _git(repo, "worktree", "lock", "--reason",
         f"claude agent agent-1 (pid {os.getpid()} start {_start_time(os.getpid())})", str(worktree))
    conn = db.get_connection()
    task = db.create_task(conn, project_id=acme["id"], title="Build the checkout flow")
    db.complete_task(conn, task, note="Built it", branch="checkout-flow")

    resp = client.post(f"/decisions/{task}/merge", data={"clean_up": "1"}, follow_redirects=False)

    assert resp.status_code == 303 and "merged=" in resp.headers["location"]
    assert not worktree.exists() and "checkout-flow" not in _git(repo, "branch", "--list")


def test_what_an_agent_left_for_you_becomes_your_item(db_path, acme):
    conn = db.get_connection()
    task = db.create_task(conn, project_id=acme["id"], title="Ship the station")
    db.claim_task(conn, task, "sess-1")

    db.complete_task(conn, task, note="Built it", left_for_human="Restart the station after merging")

    left = conn.execute("SELECT * FROM decision_requests WHERE kind = 'action' AND status = 'open'").fetchall()
    assert len(left) == 1
    assert f"#{task}" in left[0]["title"] and "Restart the station" in left[0]["question"]
    assert left[0]["assignee"] == "human"
