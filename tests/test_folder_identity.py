"""Which folder a session or a filing belongs to.

Live incident: a session started in the home directory auto-registered a project
named after the user's home folder at ~ itself. Registered folders match their
subfolders, so every unregistered project under ~ silently became part of it.
"""
import sqlite3
from pathlib import Path

import pytest

from apo import db


def _git_repo(path):
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    return path


def test_an_empty_dot_git_folder_is_not_a_repository(db_path, tmp_path):
    (tmp_path / "stray" / ".git").mkdir(parents=True)
    (tmp_path / "stray" / "proj").mkdir()

    assert db.git_root(str(tmp_path / "stray" / "proj")) is None


def test_the_home_directory_is_never_registered_as_a_project(db_path, tmp_path, monkeypatch):
    home = tmp_path / "home" / "me"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    conn = db.get_connection()

    db.register_session(conn, "in-home", str(home))
    db.register_session(conn, "above-home", str(home.parent))

    for s in db.list_sessions(conn):
        assert s["project_id"] is None, s["claude_session_id"]
    assert conn.execute("SELECT COUNT(*) FROM repositories").fetchone()[0] == 0


def test_a_session_in_a_subfolder_registers_the_git_repository_root(db_path, tmp_path):
    repo = _git_repo(tmp_path / "webapp")
    (repo / "src" / "api").mkdir(parents=True)
    conn = db.get_connection()

    db.register_session(conn, "sess-1", str(repo / "src" / "api"))

    s = db.list_sessions(conn)[0]
    assert s["project_name"] == "webapp"
    assert db.get_repository(conn, s["repository_id"])["local_path"] == str(repo)


def test_a_worktree_belongs_to_its_main_repository(db_path, tmp_path):
    repo = _git_repo(tmp_path / "webapp")
    worktree = repo / ".claude" / "worktrees" / "feature-x"
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {repo}/.git/worktrees/feature-x\n")
    conn = db.get_connection()

    db.register_session(conn, "sess-1", str(worktree))

    s = db.list_sessions(conn)[0]
    assert s["project_name"] == "webapp"
    assert db.get_repository(conn, s["repository_id"])["local_path"] == str(repo)


def test_a_registered_folder_does_not_swallow_a_separate_git_repository_inside_it(db_path, tmp_path):
    container = tmp_path / "projects"
    container.mkdir()
    inner = _git_repo(container / "newthing")
    conn = db.get_connection()
    outer = db.get_or_create_project(conn, "projects")
    db.create_repository(conn, outer["id"], "projects", str(container))

    assert db.find_repository_by_path(conn, str(inner)) is None
    db.register_session(conn, "sess-1", str(inner))
    assert db.list_sessions(conn)[0]["project_name"] == "newthing"


def test_a_registered_folder_still_matches_its_own_subfolders(db_path, tmp_path):
    repo = _git_repo(tmp_path / "webapp")
    (repo / "src").mkdir()
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "webapp")
    registered = db.create_repository(conn, project["id"], "webapp", str(repo))

    assert db.find_repository_by_path(conn, str(repo / "src"))["id"] == registered["id"]


def test_a_session_resumed_from_home_keeps_its_project(db_path, tmp_path, monkeypatch):
    """Live: after a reboot, sessions were resumed from ~ and lost their projects.
    ~ says nothing about which project a session is for; its history does."""
    home = tmp_path / "home" / "me"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    repo = _git_repo(home / "projects" / "webapp")
    conn = db.get_connection()
    db.register_session(conn, "sess-1", str(repo))

    db.register_session(conn, "sess-1", str(home))

    s = db.list_sessions(conn)[0]
    assert s["project_name"] == "webapp"
    assert s["cwd"] == str(home)


def test_reconcile_follows_a_session_into_another_folder(db_path, tmp_path):
    """A session's folder can change mid-session (cd, entering a worktree); hooks
    only report it at SessionStart, Claude Code's live view always has it."""
    first = _git_repo(tmp_path / "first")
    second = _git_repo(tmp_path / "second")
    conn = db.get_connection()
    db.register_session(conn, "sess-1", str(first))
    db.session_heartbeat(conn, "sess-1")

    db.reconcile_live_sessions(conn, [{"pid": 3, "sessionId": "sess-1", "cwd": str(second), "status": "busy"}])

    s = db.list_sessions(conn)[0]
    assert s["project_name"] == "second"
    assert s["cwd"] == str(second)


def test_upgrading_drops_a_home_directory_registration_with_no_decisions(db_path, tmp_path, monkeypatch):
    home = tmp_path / "home" / "me"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    conn = db.get_connection()
    stray = db.get_or_create_project(conn, "me")
    stray_repo = db.create_repository(conn, stray["id"], "me", str(home))
    conn.execute(
        "INSERT INTO sessions (claude_session_id, project_id, repository_id, cwd, status, started_at, last_seen_at) "
        "VALUES ('s', ?, ?, ?, 'running', '2026-10-09T00:00:00+00:00', '2026-10-09T00:00:00+00:00')",
        (stray["id"], stray_repo["id"], str(home)),
    )
    kept = db.get_or_create_project(conn, "kept")
    kept_repo = db.create_repository(conn, kept["id"], "kept", str(home.parent))
    db.create_decision_request(conn, project_id=kept["id"], repository_id=kept_repo["id"], title="Q", question="Q?")
    conn.execute("PRAGMA user_version = 5")
    conn.commit()

    conn = db.get_connection()

    names = {r["name"] for r in conn.execute("SELECT name FROM projects")}
    assert "me" not in names
    assert "kept" in names  # has a decision on record: left for a human to sort out
    session = conn.execute("SELECT project_id, repository_id FROM sessions WHERE claude_session_id = 's'").fetchone()
    assert session["project_id"] is None and session["repository_id"] is None


# --- A folder of projects ---
#
# Live incident: one session run in ~/projects registered it as a project named
# "projects". A session started later in ~/projects/third-temple-blender, before its
# `git init`, matched it as a subfolder and was filed under "projects". A decision
# filed from such a session lands in ~/projects/.claude/decisions/, where its own
# folder never sees the answer.


def _folder_of_projects(tmp_path):
    folder = tmp_path / "projects"
    _git_repo(folder / "older")
    return folder


def _session_row(conn, claude_session_id):
    return conn.execute(
        "SELECT sessions.project_id, sessions.repository_id, projects.name AS project_name FROM sessions "
        "LEFT JOIN projects ON projects.id = sessions.project_id WHERE claude_session_id = ?",
        (claude_session_id,),
    ).fetchone()


def test_a_folder_of_projects_is_never_registered_as_a_project(db_path, tmp_path):
    folder = _folder_of_projects(tmp_path)
    conn = db.get_connection()

    db.register_session(conn, "in-folder", str(folder))

    assert _session_row(conn, "in-folder")["project_id"] is None
    assert conn.execute("SELECT COUNT(*) FROM repositories").fetchone()[0] == 0


def test_a_new_folder_next_to_other_projects_is_its_own_project(db_path, tmp_path):
    folder = _folder_of_projects(tmp_path)
    (folder / "newthing").mkdir()
    conn = db.get_connection()
    db.register_session(conn, "in-folder", str(folder))

    db.register_session(conn, "in-new", str(folder / "newthing"))

    assert _session_row(conn, "in-new")["project_name"] == "newthing"
    repo = db.find_repository_by_path(conn, str(folder / "newthing"))
    assert repo["local_path"] == str(folder / "newthing")


def test_filing_from_a_folder_of_projects_does_not_register_it(db_path, tmp_path):
    folder = _folder_of_projects(tmp_path)
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")

    assert db.ensure_repository_for_project(conn, project["id"], str(folder)) is None
    assert db.find_repository_by_path(conn, str(folder / "newthing")) is None


def test_a_plain_folder_with_no_repositories_inside_is_still_a_project(db_path, tmp_path):
    notes = tmp_path / "notes"
    (notes / "drafts").mkdir(parents=True)
    conn = db.get_connection()

    db.register_session(conn, "in-notes", str(notes))

    assert _session_row(conn, "in-notes")["project_name"] == "notes"


def _registered_folder_of_projects(conn, folder):
    project = db.get_or_create_project(conn, "projects")
    repo = db.create_repository(conn, project["id"], "projects", str(folder))
    return project, repo


def _old_session(conn, claude_session_id, project, repo, cwd):
    conn.execute(
        "INSERT INTO sessions (claude_session_id, project_id, repository_id, cwd, status, started_at, last_seen_at) "
        "VALUES (?, ?, ?, ?, 'ended', '2026-11-28T00:00:00+00:00', '2026-11-28T00:00:00+00:00')",
        (claude_session_id, project["id"], repo["id"], cwd),
    )
    conn.execute(
        "INSERT INTO events (occurred_at, verb, actor, project_id, session_id, summary) "
        "VALUES ('2026-11-28T00:00:00+00:00', 'session.started', 'agent', ?, ?, 'Session started')",
        (project["id"], claude_session_id),
    )


def _upgrade(conn):
    conn.execute("PRAGMA user_version = 24")
    conn.commit()
    return db.get_connection()


def test_upgrading_drops_a_folder_of_projects_and_moves_its_sessions_to_their_own_folders(db_path, tmp_path):
    folder = _folder_of_projects(tmp_path)
    (folder / "newthing").mkdir()
    conn = db.get_connection()
    project, repo = _registered_folder_of_projects(conn, folder)
    older = db.get_or_create_project(conn, "older")
    db.create_repository(conn, older["id"], "older", str(folder / "older"))
    _old_session(conn, "in-new", project, repo, str(folder / "newthing"))
    _old_session(conn, "in-older", project, repo, str(folder / "older"))
    _old_session(conn, "in-folder", project, repo, str(folder))
    _old_session(conn, "in-gone", project, repo, str(folder / "deleted-since"))

    conn = _upgrade(conn)

    assert "projects" not in {r["name"] for r in conn.execute("SELECT name FROM projects")}
    assert db.find_repository_by_path(conn, str(folder)) is None
    assert _session_row(conn, "in-new")["project_name"] == "newthing"
    assert _session_row(conn, "in-older")["project_name"] == "older"
    for stranded in ("in-folder", "in-gone"):
        row = _session_row(conn, stranded)
        assert row["project_id"] is None and row["repository_id"] is None, stranded
    events = dict(conn.execute("SELECT session_id, project_id FROM events WHERE verb = 'session.started'").fetchall())
    assert events["in-new"] == _session_row(conn, "in-new")["project_id"]
    assert events["in-folder"] is None


@pytest.mark.parametrize("on_record", ["decision", "goal"])
def test_upgrading_keeps_a_folder_of_projects_with_something_on_record(db_path, tmp_path, on_record):
    folder = _folder_of_projects(tmp_path)
    conn = db.get_connection()
    project, repo = _registered_folder_of_projects(conn, folder)
    if on_record == "decision":
        db.create_decision_request(conn, project_id=project["id"], repository_id=repo["id"], title="Q", question="Q?")
    else:
        db.create_outcome(conn, project_id=project["id"], title="Ship it")

    conn = _upgrade(conn)

    assert db.find_repository_by_path(conn, str(folder))["id"] == repo["id"]


# --- A folder that was renamed or moved ---
#
# Live incident: ~/projects/passiveIncome2 was renamed to ~/projects/basari. Its row
# kept the old path, a session in the new folder registered it a second time, and
# answering a decision recreated the old folder to write into.


def _renamed(tmp_path, project_name="basari"):
    """A project whose folder held a decision and was then renamed on disk."""
    old = tmp_path / "x" / "passiveIncome2"
    old.mkdir(parents=True)
    conn = db.get_connection()
    project = db.get_or_create_project(conn, project_name)
    repo = db.create_repository(conn, project["id"], "passiveIncome2", str(old))
    decision_id = db.create_decision_request(
        conn, project_id=project["id"], repository_id=repo["id"], title="Pick a host", question="Q?",
    )
    new = tmp_path / "x" / "basari"
    old.rename(new)
    return conn, project, repo, decision_id, old, new


def _index(folder):
    path = folder / ".claude" / "decisions" / "INDEX.md"
    return path.read_text() if path.exists() else ""


def test_relocating_a_folder_updates_its_path_and_name_in_place(db_path, tmp_path):
    conn, project, repo, decision_id, old, new = _renamed(tmp_path)

    result = db.relocate_repository(conn, repo["id"], str(new))

    moved = db.get_repository(conn, repo["id"])
    assert moved["local_path"] == str(new) and moved["name"] == "basari"
    assert result["repository"]["id"] == repo["id"] and result["old_path"] == str(old)
    assert db.get_decision_request(conn, decision_id)["repository_id"] == repo["id"]
    assert f"| OPEN | {decision_id:04d} |" in _index(new)
    assert not old.exists()


def test_relocating_folds_in_the_copy_a_session_registered_at_the_new_path(db_path, tmp_path):
    conn, project, repo, decision_id, old, new = _renamed(tmp_path)
    db.register_session(conn, "in-new-folder", str(new))
    twin = db.find_repository_by_path(conn, str(new))
    assert twin["id"] != repo["id"] and twin["project_id"] == project["id"]
    later = db.create_task(conn, project_id=project["id"], title="Filed from the new folder", repository_id=twin["id"])

    result = db.relocate_repository(conn, repo["id"], str(new))

    assert db.get_repository(conn, twin["id"]) is None
    rows = conn.execute("SELECT id, name, local_path FROM repositories WHERE project_id = ?", (project["id"],)).fetchall()
    assert [(r["id"], r["name"], r["local_path"]) for r in rows] == [(repo["id"], "basari", str(new))]
    assert db.get_decision_request(conn, later)["repository_id"] == repo["id"]
    session = conn.execute("SELECT repository_id FROM sessions WHERE claude_session_id = 'in-new-folder'").fetchone()
    assert session["repository_id"] == repo["id"]
    assert result["folded"] == 1 and result["decisions"] == 1 and result["sessions"] == 1
    index = _index(new)
    assert f"{decision_id:04d}" in index and f"{later:04d}" in index
    assert not old.exists()


def test_after_relocating_answers_and_moves_land_in_the_new_folder(db_path, tmp_path):
    conn, project, repo, decision_id, old, new = _renamed(tmp_path)
    db.register_session(conn, "in-new-folder", str(new))
    db.relocate_repository(conn, repo["id"], str(new))

    db.answer_decision_request(conn, decision_id, "Use Fly.")

    assert f"| ANSWERED | {decision_id:04d} |" in _index(new)
    assert "Use Fly." in (new / ".claude" / "decisions" / f"{decision_id:04d}-pick-a-host.md").read_text()
    assert not old.exists()


def test_the_renamed_folder_repro_writes_nothing_into_the_old_path(db_path, tmp_path):
    """The task's steps: register a, file there, mv a b, start a session in b (which
    registers b a second time), answer. Before relocating, nothing recreates a; after
    it, the answer is written under b."""
    conn, project, repo, decision_id, old, new = _renamed(tmp_path)
    second = db.create_decision_request(
        conn, project_id=project["id"], repository_id=repo["id"], title="Pick a region", question="Q?",
    )
    db.register_session(conn, "in-new-folder", str(new))
    twin = db.find_repository_by_path(conn, str(new))

    db.answer_decision_request(conn, decision_id, "Use Fly.")
    db.move_item(conn, second, twin["id"])
    assert not old.exists()
    assert any(str(old) in e["message"] for e in db.recent_sync_errors(conn, limit=50))

    db.relocate_repository(conn, repo["id"], str(new))

    assert not old.exists()
    assert f"| ANSWERED | {decision_id:04d} |" in _index(new)
    assert f"| OPEN | {second:04d} |" in _index(new)
    assert "Use Fly." in (new / ".claude" / "decisions" / f"{decision_id:04d}-pick-a-host.md").read_text()
    assert db.recent_sync_errors(conn, unresolved_only=True) == []


def test_a_relocated_folder_does_not_come_back_when_a_stale_session_in_it_is_seen_again(db_path, tmp_path):
    """Live incident (#471): the old dev folder was relocated, then reappeared as
    "Not found on disk". A background job left from before the move is still listed by
    `claude agents` with the old folder as its cwd; each time its session row was
    re-registered, that cwd auto-registered the folder that no longer exists."""
    conn, project, repo, decision_id, old, new = _renamed(tmp_path)
    db.register_session(conn, "stale-job", str(old))
    db.relocate_repository(conn, repo["id"], str(new))
    db.session_end(conn, "stale-job", "process_gone")

    db.reconcile_live_sessions(conn, [
        {"id": "stalejob", "kind": "background", "sessionId": "stale-job", "cwd": str(old), "state": "blocked"},
    ])

    rows = conn.execute("SELECT id, local_path FROM repositories").fetchall()
    assert [(r["id"], r["local_path"]) for r in rows] == [(repo["id"], str(new))]
    assert db.missing_folders(conn) == []
    session = conn.execute("SELECT project_id, repository_id FROM sessions "
                           "WHERE claude_session_id = 'stale-job'").fetchone()
    assert (session["project_id"], session["repository_id"]) == (project["id"], repo["id"])


def test_a_session_seen_in_a_folder_that_is_not_on_disk_registers_nothing(db_path, tmp_path):
    conn = db.get_connection()
    gone = tmp_path / "x" / "gone"

    db.register_session(conn, "nowhere", str(gone))
    db.reconcile_live_sessions(conn, [{"sessionId": "moved-off", "cwd": str(gone), "status": "idle"}])

    assert conn.execute("SELECT COUNT(*) FROM repositories").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 0


def test_relocating_refuses_an_unknown_folder_a_missing_path_and_another_projects_folder(db_path, tmp_path):
    conn, project, repo, decision_id, old, new = _renamed(tmp_path)
    other = db.get_or_create_project(conn, "globex")
    theirs = tmp_path / "x" / "globex"
    theirs.mkdir()
    db.create_repository(conn, other["id"], "globex", str(theirs))

    for repository_id, path, says in ((9999, str(new), "No folder"),
                                      (repo["id"], str(tmp_path / "x" / "nowhere"), "isn't a folder"),
                                      (repo["id"], str(theirs), "globex"),
                                      (repo["id"], str(Path.home()), "home folder"),
                                      (repo["id"], "", "full new path"),
                                      (repo["id"], "x/basari", "full new path")):
        try:
            db.relocate_repository(conn, repository_id, path)
        except ValueError as exc:
            assert says in str(exc)
        else:
            raise AssertionError(f"expected ValueError for {path}")

    assert db.get_repository(conn, repo["id"])["local_path"] == str(old)
    assert not old.exists()


def test_a_failed_relocate_changes_nothing(db_path, tmp_path):
    conn, project, repo, decision_id, old, new = _renamed(tmp_path)
    db.register_session(conn, "in-new-folder", str(new))
    twin = db.find_repository_by_path(conn, str(new))
    conn.execute("CREATE TEMP TRIGGER fail BEFORE UPDATE OF local_path ON repositories "
                 "BEGIN SELECT RAISE(ABORT, 'disk on fire'); END")

    with pytest.raises(sqlite3.Error):
        db.relocate_repository(conn, repo["id"], str(new))
    conn.commit()

    assert db.get_repository(conn, twin["id"]) is not None
    assert db.get_repository(conn, repo["id"])["local_path"] == str(old)
    session = conn.execute("SELECT repository_id FROM sessions WHERE claude_session_id = 'in-new-folder'").fetchone()
    assert session["repository_id"] == twin["id"]


def test_missing_folders_are_listed(db_path, tmp_path):
    conn, project, repo, decision_id, old, new = _renamed(tmp_path)
    here = tmp_path / "x" / "here"
    here.mkdir()
    other = db.get_or_create_project(conn, "globex")
    db.create_repository(conn, other["id"], "here", str(here))

    missing = db.missing_folders(conn)

    assert [(m["id"], m["local_path"], m["project_name"]) for m in missing] == [(repo["id"], str(old), "basari")]
