"""Agents is where agent work is followed from queued to finished: one board, by stage,
across projects or scoped to one, each card naming the task it works on."""
import re

import pytest
from fastapi.testclient import TestClient

from apo import db


@pytest.fixture
def client(db_path):
    from apo.web import app

    return TestClient(app.app)


@pytest.fixture
def world(db_path, tmp_path):
    (tmp_path / "acme").mkdir()
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")
    db.ensure_repository_for_project(conn, project["id"], str(tmp_path / "acme"))
    queued = db.create_task(conn, project_id=project["id"], title="Queued task")
    working = db.create_task(conn, project_id=project["id"], title="Being built")

    db.register_session(conn, "busy-1", str(tmp_path / "acme"))
    db.session_heartbeat(conn, "busy-1")
    db.claim_task(conn, working, "busy-1")
    db.register_session(conn, "asking-1", str(tmp_path / "acme"))
    db.session_heartbeat(conn, "asking-1")
    db.create_decision_request(conn, project_id=project["id"], title="Which host?", question="?",
                               origin_session_id="asking-1")
    db.session_stop(conn, "asking-1")
    db.register_session(conn, "done-1", str(tmp_path / "acme"))
    db.session_heartbeat(conn, "done-1")
    db.session_stop(conn, "done-1")
    ids = {r["claude_session_id"]: r["id"] for r in conn.execute("SELECT id, claude_session_id FROM sessions")}
    return {"project": project, "queued": queued, "working": working, **ids}


def _stage(html, key):
    found = re.search(rf'<section[^>]*data-project="__stage_{key}__".*?</section>', html, re.S)
    return found.group(0) if found else ""


def test_agents_has_its_own_place_in_the_top_bar(client, world):
    html = client.get("/projects/agents").text

    nav = re.search(r'<nav class="app-nav".*?</nav>', html, re.S).group(0)
    assert re.search(r'<a href="/projects/agents" aria-current="page">', nav)


@pytest.mark.parametrize("path", ["/projects/agents", "/projects/{pid}/agents"])
def test_the_board_groups_sessions_by_stage(client, world, path):
    html = client.get(path.format(pid=world["project"]["id"])).text

    assert 'id="session-card-%d"' % world["asking-1"] in _stage(html, "needs_you")
    assert 'id="session-card-%d"' % world["busy-1"] in _stage(html, "running")
    assert 'id="session-card-%d"' % world["done-1"] in _stage(html, "finished")
    queued = _stage(html, "queued")
    assert f'action="/decisions/{world["queued"]}/start"' in queued and "Queued task" in queued


def test_a_card_names_the_task_it_works_on(client, world):
    html = client.get("/projects/agents").text

    card = re.search(r'<article[^>]*id="session-card-%d".*?</article>' % world["busy-1"], html, re.S).group(0)
    assert f'href="/decisions/{world["working"]}"' in card and "Being built" in card


def test_the_summary_tiles_jump_to_their_stage(client, world):
    html = client.get("/projects/agents").text

    for key in ("needs_you", "running", "finished"):
        assert f'href="#stage-{key}"' in html and f'id="stage-{key}"' in html


def test_the_board_can_be_walked_with_the_keyboard(client, world):
    html = client.get("/projects/agents").text

    assert "data-keylist" in html and html.count("data-keyitem") >= 3


def test_work_in_progress_links_to_the_session_working_on_it(client, world):
    html = client.get(f"/projects/{world['project']['id']}/work").text

    row = re.search(r'<li[^>]*>(?:(?!</li>).)*Being built.*?</li>', html, re.S).group(0)
    assert f'href="/sessions/{world["busy-1"]}"' in row
