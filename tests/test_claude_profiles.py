"""A project's sessions can run under another Claude Code profile than the
dashboard's own (a work account's, set by the folder's .envrc). `claude --bg`,
`--resume` and `claude stop` only see the sessions of the profile they run in, so
what the dashboard starts, resumes or stops for a project runs under the profile
that keeps the project's transcripts. The default ~/.claude is reached by leaving
CLAUDE_CONFIG_DIR unset: pointing it at ~/.claude would also move ~/.claude.json."""
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apo import claude_runtime
from apo import db


@pytest.fixture
def work(tmp_path, monkeypatch):
    """The dashboard runs from a shell without CLAUDE_CONFIG_DIR; a work profile is
    named in APO_CLAUDE_CONFIG_DIRS."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    work = tmp_path / "work-profile"
    monkeypatch.setenv("APO_CLAUDE_CONFIG_DIRS", str(work))
    return work


def _default() -> Path:
    return Path.home() / ".claude"


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """Logs folder|CLAUDE_CONFIG_DIR|arguments for every call. A stop succeeds only in
    the profile that runs the session (set .knows to it)."""
    log = tmp_path / "claude-calls.log"
    knows = tmp_path / "stop-knows"
    fake = tmp_path / "fake-claude"
    fake.write_text(
        "#!/bin/sh\n"
        f'printf "%s|%s|%s\\n" "$PWD" "${{CLAUDE_CONFIG_DIR-unset}}" "$*" >> {log}\n'
        'case "$1" in\n'
        "  agents) echo '[]' ;;\n"
        f'  stop) if [ "${{CLAUDE_CONFIG_DIR-unset}}" = "$(cat {knows} 2>/dev/null)" ]; then echo "Stopped $2"; '
        'else echo "No background session $2" >&2; exit 1; fi ;;\n'
        "  *) echo 'Started background session 3f2a9c1b (claude attach 3f2a9c1b)' ;;\n"
        "esac\n"
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("APO_CLAUDE_BIN", str(fake))

    class Fake:
        def calls(self):
            if not log.exists():
                return []
            return [tuple(line.split("|", 2)) for line in log.read_text().splitlines() if not line.endswith("|agents --json")]

        def stop_works_in(self, profile):
            knows.write_text("unset" if profile is None else str(profile))

    return Fake()


@pytest.fixture
def client(db_path):
    from apo.web import app

    return TestClient(app.app)


@pytest.fixture
def weimark(db_path, tmp_path):
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "weimark")
    (tmp_path / "weimark").mkdir()
    db.ensure_repository_for_project(conn, project["id"], str(tmp_path / "weimark"))
    return project, str(tmp_path / "weimark")


def _transcript(profile: Path, folder: str, sid: str) -> None:
    slug = profile / "projects" / re.sub(r"[^A-Za-z0-9]", "-", folder)
    slug.mkdir(parents=True, exist_ok=True)
    (slug / f"{sid}.jsonl").write_text('{"type": "user"}\n')


def _session(conn, sid, folder, profile, kind=None, agent_id="3f2a9c1b", status="idle", ended=False, minutes_ago=1):
    db.register_session(conn, sid, folder)
    if profile is not None:
        _transcript(profile, folder, sid)
    if kind:
        db.reconcile_live_sessions(conn, [{"id": agent_id, "kind": kind, "sessionId": sid, "cwd": folder,
                                           "status": status}])
    db.session_stop(conn, sid)
    db.record_session_summary(conn, sid, "Fixed the login test.", last_prompt="Fix it", context_tokens=20_000)
    seen = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    conn.execute("UPDATE sessions SET last_stop_at = ?, last_seen_at = ? WHERE claude_session_id = ?",
                 (seen, seen, sid))
    conn.commit()
    if ended:
        db.session_end(conn, sid, "exit")
    return db.get_session(conn, sid)["id"]


# --- the runtime ---


def test_a_start_in_another_profile_runs_with_claude_config_dir_set_to_it(work, fake_claude, tmp_path):
    claude_runtime.start_background(str(tmp_path), "Fix it", resume="s-1", profile=work)

    assert fake_claude.calls() == [(str(tmp_path), str(work), "--bg --resume s-1 Fix it")]


def test_a_start_in_the_default_profile_leaves_claude_config_dir_unset(work, fake_claude, tmp_path):
    claude_runtime.start_background(str(tmp_path), "Fix it", profile=_default())
    claude_runtime.start_background(str(tmp_path), "Fix it")

    assert [call[1] for call in fake_claude.calls()] == ["unset", "unset"]


def test_the_default_profile_is_reached_by_unsetting_claude_config_dir_never_by_pointing_it_there(
        tmp_path, monkeypatch, fake_claude):
    """A dashboard that itself runs under a work profile still reaches ~/.claude."""
    work = tmp_path / "work-profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work))
    monkeypatch.setenv("APO_CLAUDE_CONFIG_DIRS", str(_default()))

    claude_runtime.start_background(str(tmp_path), "Fix it", profile=_default())
    claude_runtime.start_background(str(tmp_path), "Fix it", profile=work)
    claude_runtime.list_agents()

    log = (tmp_path / "claude-calls.log").read_text().splitlines()
    assert [line.split("|")[1] for line in log] == ["unset", str(work), str(work), "unset"]


def test_a_sessions_profile_is_the_one_keeping_its_transcript(work, tmp_path):
    _transcript(work, str(tmp_path), "w-1")
    _transcript(_default(), str(tmp_path), "d-1")

    assert claude_runtime.session_profile("w-1") == work
    assert claude_runtime.session_profile("d-1") == _default()
    assert claude_runtime.session_profile("nowhere") is None


def test_stop_runs_in_the_sessions_profile(work, fake_claude):
    fake_claude.stop_works_in(work)

    assert claude_runtime.stop_background("3f2a9c1b", profile=work) is True
    assert [call[1:] for call in fake_claude.calls()] == [(str(work), "stop 3f2a9c1b")]


def test_stop_tries_every_profile_when_it_doesnt_know_the_sessions(work, fake_claude):
    fake_claude.stop_works_in(work)

    assert claude_runtime.stop_background("3f2a9c1b") is True
    assert [call[1:] for call in fake_claude.calls()] == [("unset", "stop 3f2a9c1b"), (str(work), "stop 3f2a9c1b")]


def test_stop_says_why_when_no_profile_knows_the_session(work, fake_claude, tmp_path):
    fake_claude.stop_works_in(tmp_path / "elsewhere")

    with pytest.raises(claude_runtime.LaunchError, match="No background session 3f2a9c1b"):
        claude_runtime.stop_background("3f2a9c1b", profile=work)
    assert len(fake_claude.calls()) == 2


# --- which profile a project uses ---


def test_a_projects_profile_is_where_its_latest_sessions_transcript_is(work, weimark):
    project, folder = weimark
    conn = db.get_connection()
    _session(conn, "old", folder, _default(), minutes_ago=60)
    _session(conn, "new", folder, work, minutes_ago=5)
    _session(conn, "gone", folder, None, minutes_ago=1)

    assert db.claude_profile_for_path(conn, folder) == work


def test_a_session_started_in_a_terminal_says_more_about_the_projects_profile_than_a_background_one(work, weimark):
    project, folder = weimark
    conn = db.get_connection()
    _session(conn, "t-1", folder, work, kind="interactive", agent_id="aa11bb22", minutes_ago=60)
    _session(conn, "bg-1", folder, _default(), kind="background", minutes_ago=5)

    assert db.claude_profile_for_path(conn, folder) == work


def test_a_project_apo_has_seen_no_sessions_of_has_no_profile(work, weimark):
    project, folder = weimark

    assert db.claude_profile_for_path(db.get_connection(), folder) is None
    assert db.claude_profile_for_path(db.get_connection(), "/nowhere") is None


# --- the dashboard ---


def test_starting_a_task_runs_it_under_its_projects_profile(client, work, weimark, fake_claude):
    project, folder = weimark
    conn = db.get_connection()
    _session(conn, "w-1", folder, work, ended=True)
    task_id = db.create_task(conn, project_id=project["id"], title="Fix the export", detail="CSV export is broken")

    resp = client.post(f"/decisions/{task_id}/start", follow_redirects=False)

    assert resp.status_code == 303 and "launch_error" not in resp.headers["location"]
    [(cwd, profile, args)] = fake_claude.calls()
    assert (cwd, profile) == (folder, str(work)) and args.startswith("--bg ")


def test_starting_a_task_in_a_default_profile_project_leaves_claude_config_dir_unset(client, work, weimark,
                                                                                     fake_claude):
    project, folder = weimark
    conn = db.get_connection()
    _session(conn, "d-1", folder, _default(), ended=True)
    task_id = db.create_task(conn, project_id=project["id"], title="Fix the export", detail="CSV export is broken")

    client.post(f"/decisions/{task_id}/start")

    assert [call[1] for call in fake_claude.calls()] == ["unset"]


def test_applying_an_answer_resumes_the_session_that_asked_in_its_profile(client, work, weimark, fake_claude):
    project, folder = weimark
    conn = db.get_connection()
    _session(conn, "sess-1", folder, work)
    decision_id = db.create_decision_request(conn, project_id=project["id"], origin_session_id="sess-1",
                                             title="Queue backend", question="Postgres or SQLite?")
    db.session_end(conn, "sess-1", "prompt_input_exit")
    db.answer_decision_request(conn, decision_id, "Postgres", source="dashboard")

    client.post(f"/decisions/{decision_id}/apply")

    assert fake_claude.calls() == [(folder, str(work), f"--bg --resume sess-1 /decisions #{decision_id} --here")]


def test_resuming_after_the_usage_limit_runs_in_the_sessions_profile(client, work, weimark, fake_claude):
    project, folder = weimark
    conn = db.get_connection()
    session_id = _session(conn, "s-1", folder, work, ended=True)

    client.post(f"/sessions/{session_id}/resume")

    [(cwd, profile, args)] = fake_claude.calls()
    assert profile == str(work) and args.startswith("--bg --resume s-1 ")


def test_a_scheduled_resume_runs_in_the_sessions_profile(work, weimark, fake_claude):
    from apo.web import app

    project, folder = weimark
    conn = db.get_connection()
    _session(conn, "s-1", folder, work, ended=True)
    db.schedule_resume(conn, "s-1", datetime.now(timezone.utc) - timedelta(minutes=1))

    app.run_scheduled_resumes()

    [(cwd, profile, args)] = fake_claude.calls()
    assert profile == str(work) and args.startswith("--bg --resume s-1 ")


def test_a_session_resumed_from_a_default_profile_project_leaves_claude_config_dir_unset(client, work, weimark,
                                                                                         fake_claude):
    project, folder = weimark
    conn = db.get_connection()
    session_id = _session(conn, "s-1", folder, _default(), ended=True)

    client.post(f"/sessions/{session_id}/resume")

    assert [call[1] for call in fake_claude.calls()] == ["unset"]


def test_continuing_a_background_session_stops_and_resumes_it_in_its_profile(client, work, weimark, fake_claude):
    project, folder = weimark
    conn = db.get_connection()
    session_id = _session(conn, "s-1", folder, work, kind="background")
    fake_claude.stop_works_in(work)

    resp = client.post(f"/sessions/{session_id}/continue", data={"message": "Now add a test", "how": "resume"},
                       follow_redirects=False)

    assert "error" not in resp.headers["location"]
    calls = fake_claude.calls()
    assert [call[1:] for call in calls] == [(str(work), "stop 3f2a9c1b"), (str(work), "--bg --resume s-1 Now add a test")]
    assert calls[1][0] == folder


def test_stop_reaches_a_background_session_in_another_profile(client, work, weimark, fake_claude):
    project, folder = weimark
    conn = db.get_connection()
    session_id = _session(conn, "bg-1", folder, work, kind="background", status="busy")
    fake_claude.stop_works_in(work)

    resp = client.post(f"/sessions/{session_id}/stop", follow_redirects=False)

    assert resp.status_code == 303 and "launch_error" not in resp.headers["location"]
    assert [call[1:] for call in fake_claude.calls()] == [(str(work), "stop 3f2a9c1b")]


def test_stop_finds_a_background_session_whose_transcript_it_cant_find(client, work, weimark, fake_claude):
    project, folder = weimark
    conn = db.get_connection()
    session_id = _session(conn, "bg-1", folder, None, kind="background", status="busy")
    fake_claude.stop_works_in(work)

    resp = client.post(f"/sessions/{session_id}/stop", follow_redirects=False)

    assert "launch_error" not in resp.headers["location"]
    assert [call[1:] for call in fake_claude.calls()] == [("unset", "stop 3f2a9c1b"), (str(work), "stop 3f2a9c1b")]
