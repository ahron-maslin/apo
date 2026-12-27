"""An item filed over MCP lands in one of its project's folders. The MCP server runs in
whichever folder its Claude Code process started in, and outlives /resume, so its cwd
can be none of the project's folders. With several folders, items were saved with no
folder, so they were in no INDEX.md and no agent saw them (61 in one live project)."""
import os

import pytest

from apo import db, mcp_server


@pytest.fixture
def globex(db_path, tmp_path, monkeypatch):
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "Globex")
    root = tmp_path / "globex"
    repos = []
    for folder in (root, root / "dashboard", root / "code" / "app"):
        folder.mkdir(parents=True)
        repos.append(db.create_repository(conn, project["id"], folder.name, str(folder)))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    return project, repos


def _index(repo):
    path = os.path.join(repo["local_path"], ".claude", "decisions", "INDEX.md")
    return open(path).read() if os.path.exists(path) else ""


def _folder(item_id):
    return db.get_decision_request(db.get_connection(), item_id)["repository_id"]


def _in_session(monkeypatch, session_id, cwd, globex):
    """Another session works in the project's root after this one started, so the
    project's default folder (where a session last worked) is not this session's."""
    conn = db.get_connection()
    db.register_session(conn, session_id, str(cwd))
    db.register_session(conn, "someone-else", globex[1][0]["local_path"])
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session_id)


FILERS = {
    "decision": lambda title: mcp_server.create_decision_request(project="Globex", title=title, question="Which?"),
    "action": lambda title: mcp_server.create_action_request(project="Globex", title=title, question="Do it."),
}


@pytest.mark.parametrize("kind", FILERS)
def test_an_item_lands_in_the_folder_its_session_works_in(globex, monkeypatch, kind):
    _, (_, dash, _) = globex
    _in_session(monkeypatch, "sess-dash", dash["local_path"], globex)

    item_id = FILERS[kind]("Rotate the key")["id"]

    assert _folder(item_id) == dash["id"]
    assert "Rotate the key" in _index(dash)


@pytest.mark.parametrize("kind", FILERS)
def test_a_session_resumed_outside_its_folder_still_files_into_it(globex, monkeypatch, kind):
    _, (_, dash, _) = globex
    _in_session(monkeypatch, "sess-dash", dash["local_path"], globex)
    conn = db.get_connection()
    conn.execute("UPDATE sessions SET cwd = ? WHERE claude_session_id = 'sess-dash'", (os.getcwd(),))
    conn.commit()

    assert _folder(FILERS[kind]("Rotate the key")["id"]) == dash["id"]


@pytest.mark.parametrize("kind", FILERS)
def test_with_no_session_to_go_by_an_item_lands_in_the_default_folder(globex, kind):
    project, _ = globex

    item_id = FILERS[kind]("Rotate the key")["id"]

    default = db.default_repository(db.get_connection(), project["id"])
    assert _folder(item_id) == default["id"]
    assert "Rotate the key" in _index(default)


def test_a_session_in_another_projects_folder_is_not_followed(globex, monkeypatch, tmp_path):
    project, _ = globex
    conn = db.get_connection()
    other = db.get_or_create_project(conn, "Initech")
    (tmp_path / "initech").mkdir()
    db.create_repository(conn, other["id"], "initech", str(tmp_path / "initech"))
    _in_session(monkeypatch, "sess-initech", tmp_path / "initech", globex)

    item_id = FILERS["action"]("Rotate the key")["id"]

    assert _folder(item_id) == db.default_repository(conn, project["id"])["id"]


def test_the_servers_own_folder_still_comes_first(globex, monkeypatch):
    _, (root, dash, _) = globex
    _in_session(monkeypatch, "sess-dash", dash["local_path"], globex)
    monkeypatch.chdir(root["local_path"])

    assert _folder(FILERS["action"]("Rotate the key")["id"]) == root["id"]


def test_goal_steps_land_in_the_folder_their_session_works_in(globex, monkeypatch):
    _, (_, _, app) = globex
    _in_session(monkeypatch, "sess-app", app["local_path"], globex)

    created = mcp_server.create_outcome(project="Globex", title="Launch", steps=[{"title": "Wire it", "owner": "agent"}])
    added = mcp_server.add_step(outcome_id=created["id"], title="Test it", owner="agent")

    assert [_folder(i) for i in (*created["step_ids"], added["id"])] == [app["id"], app["id"]]
    assert created["folder"] == added["folder"] == app["local_path"]


def test_filing_from_the_cli_outside_every_folder_uses_the_default(globex):
    project, _ = globex
    conn = db.get_connection()

    _, repository_id = db.resolve_project_for_filing(conn, "Globex", os.getcwd())

    assert repository_id == db.default_repository(conn, project["id"])["id"]


# --- the items filed before this was fixed ---


def _upgrade(conn):
    conn.execute("PRAGMA user_version = 27")
    conn.commit()
    return db.get_connection()


def test_upgrading_places_every_folderless_item_and_rewrites_the_indexes(globex, tmp_path):
    project, (root, dash, app) = globex
    conn = db.get_connection()
    db.register_session(conn, "sess-dash", dash["local_path"])
    db.register_session(conn, "sess-app", app["local_path"])
    db.register_session(conn, "sess-root", root["local_path"])
    filed = db.create_action_request(conn, project_id=project["id"], title="Paste the token", question="Do it.",
                                     origin_session_id="sess-dash")
    goal = db.create_outcome(conn, project["id"], "Launch", created_by="agent", session_id="sess-app")
    step = db.create_task(conn, project_id=project["id"], title="Wire the map", outcome_id=goal)
    orphan = db.create_decision_request(conn, project_id=project["id"], title="Old question", question="Which?")
    placed = db.create_task(conn, project_id=project["id"], title="Already placed", repository_id=root["id"])
    single = db.get_or_create_project(conn, "Solo")
    (tmp_path / "solo").mkdir()
    solo = db.create_repository(conn, single["id"], "solo", str(tmp_path / "solo"))
    solo_item = db.create_task(conn, project_id=single["id"], title="Solo task")
    homeless = db.get_or_create_project(conn, "Nowhere")
    homeless_item = db.create_task(conn, project_id=homeless["id"], title="No folder anywhere")
    for item_id in (filed, step, orphan, solo_item, homeless_item):
        assert _folder(item_id) is None
    assert "Paste the token" not in _index(dash)
    default = db.default_repository(conn, project["id"])

    conn = _upgrade(conn)

    assert _folder(filed) == dash["id"]
    assert _folder(step) == app["id"]
    assert _folder(orphan) == default["id"] == root["id"]
    assert _folder(placed) == root["id"]
    assert _folder(solo_item) == solo["id"]
    assert _folder(homeless_item) is None
    assert "Paste the token" in _index(dash)
    assert "Wire the map" in _index(app)
    assert "Old question" in _index(default)
    assert os.path.exists(os.path.join(dash["local_path"], ".claude", "decisions", f"{filed:04d}-paste-the-token.md"))


def test_a_folder_gone_from_disk_does_not_stop_the_upgrade(globex):
    project, (root, dash, _) = globex
    conn = db.get_connection()
    db.register_session(conn, "sess-dash", dash["local_path"])
    item_id = db.create_action_request(conn, project_id=project["id"], title="Paste the token", question="Do it.",
                                       origin_session_id="sess-dash")
    os.rename(dash["local_path"], dash["local_path"] + "-moved")

    conn = _upgrade(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert _folder(item_id) == dash["id"]
