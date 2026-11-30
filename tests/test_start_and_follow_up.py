"""Starting agent work and following up on something take one step from where you are:
one New-work form with Start now in sight, a follow-up from any item or session, and
Start on every ready task, goal step and checked row."""
import json
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apo import db


@pytest.fixture
def client(db_path):
    from apo.web import app

    return TestClient(app.app)


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    log = tmp_path / "claude-calls.log"
    fake = tmp_path / "fake-claude"
    fake.write_text("#!/bin/sh\n"
                    f'printf "%s|%s\\n" "$PWD" "$*" >> {log}\n'
                    'case "$1" in\n'
                    "  agents) echo '[]' ;;\n"
                    "  *) echo 'Started background session 3f2a9c1b (claude attach 3f2a9c1b)' ;;\n"
                    "esac\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("APO_CLAUDE_BIN", str(fake))
    return lambda: [line for line in log.read_text().splitlines() if "|agents" not in line] if log.exists() else []


@pytest.fixture
def acme(db_path, tmp_path):
    folder = tmp_path / "acme"
    folder.mkdir()
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")
    db.ensure_repository_for_project(conn, project["id"], str(folder))
    return project


def _form(html, action):
    return re.search(rf'<form[^>]*action="{re.escape(action)}".*?</form>', html, re.S).group(0)


def _outside_more(form):
    return re.sub(r'<details class="new-work-more.*?</details>', "", form, flags=re.S)


def test_start_now_sits_beside_add_on_both_new_work_forms(client, acme):
    project_form = _form(client.get(f"/projects/{acme['id']}/work").text, f"/projects/{acme['id']}/items")
    all_form = _form(client.get("/projects/work").text, "/projects/items")

    assert 'name="run_now"' in _outside_more(project_form)
    assert 'name="run_now"' in _outside_more(all_form)


def test_new_work_from_all_projects_can_start_now(client, acme, fake_claude):
    resp = client.post("/projects/items", data={"project": str(acme["id"]), "kind": "task", "title": "Add rate limits",
                                               "run_now": "1"}, follow_redirects=False)

    assert resp.status_code == 303
    assert len(fake_claude()) == 1 and "--bg" in fake_claude()[0]


def test_adding_work_says_so_with_a_link_to_it(client, acme):
    resp = client.post(f"/projects/{acme['id']}/items", data={"kind": "task", "title": "Add rate limits"},
                       follow_redirects=False)

    item_id = db.get_connection().execute("SELECT MAX(id) FROM decision_requests").fetchone()[0]
    added = json.loads(__import__("urllib.parse").parse.unquote(resp.cookies["apo_added"]))
    assert added["href"] == f"/decisions/{item_id}" and "Add rate limits" in added["label"]


def test_an_item_offers_a_follow_up_that_starts_from_it(client, acme):
    conn = db.get_connection()
    goal = db.create_outcome(conn, acme["id"], "Launch")
    task = db.create_task(conn, project_id=acme["id"], title="Build checkout", outcome_id=goal)

    page = client.get(f"/decisions/{task}").text
    link = f'/projects/{acme["id"]}/work?follow={task}#new-work'
    assert f'href="{link}"' in page

    form = _form(client.get(f"/projects/{acme['id']}/work", params={"follow": task}).text, f"/projects/{acme['id']}/items")
    assert f"#{task}" in form and "Build checkout" in form
    assert re.search(rf'<option value="{goal}" selected', form)


def test_a_session_offers_a_follow_up(client, acme, tmp_path):
    conn = db.get_connection()
    db.register_session(conn, "sess-follow-1", str(tmp_path / "acme"))
    session = conn.execute("SELECT id FROM sessions").fetchone()["id"]

    page = client.get(f"/sessions/{session}").text
    assert f'href="/projects/{acme["id"]}/work?session={session}#new-work"' in page

    form = _form(client.get(f"/projects/{acme['id']}/work", params={"session": session}).text,
                 f"/projects/{acme['id']}/items")
    assert f"/sessions/{session}" in form


def test_now_has_a_way_to_add_work(client, acme):
    assert 'href="/projects/work#new-work"' in client.get("/").text


def test_a_ready_task_can_be_started_from_its_row(client, acme, fake_claude):
    task = db.create_task(db.get_connection(), project_id=acme["id"], title="Build checkout")
    work = f"/projects/{acme['id']}/work"

    assert f'action="/decisions/{task}/start"' in client.get(work).text

    resp = client.post(f"/decisions/{task}/start", data={"next": work}, follow_redirects=False)
    assert resp.headers["location"] == work and len(fake_claude()) == 1


def test_a_ready_agent_step_can_be_started_from_its_goal(client, acme):
    conn = db.get_connection()
    goal = db.create_outcome(conn, acme["id"], "Launch")
    step = db.add_step(conn, goal, "Build checkout", "agent")

    assert f'action="/decisions/{step}/start"' in client.get(f"/outcomes/{goal}").text


def test_checked_ready_tasks_can_be_started_together(client, acme, fake_claude):
    conn = db.get_connection()
    ids = [db.create_task(conn, project_id=acme["id"], title=t) for t in ("One", "Two")]

    assert 'value="start"' in client.get(f"/projects/{acme['id']}/work").text
    resp = client.post("/bulk", data={"action": "start", "ids": ids, "next": "/projects/work"}, follow_redirects=False)

    assert resp.status_code == 303 and "bulk=" in resp.headers["location"]
    assert len(fake_claude()) == 2


PALETTE = str(Path(__file__).resolve().parent.parent / "src" / "apo" / "web" / "static" / "palette.js")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_palette_adds_a_task_starts_one_or_adds_one_for_you():
    data = {"projects": [{"id": 4, "name": "acme"}], "requests": [], "pages": []}
    script = (f"const P = require({json.dumps(PALETTE)}); const d = {json.dumps(data)};"
              "console.log(JSON.stringify(['task acme Add limits', 'run acme Add limits', 'me acme Call the bank']"
              ".map(t => P.parseCommand(t, d))));")
    task, run, me = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

    assert task["run"] == {"method": "post", "action": "/projects/4/items", "fields": {"kind": "task", "title": "Add limits"}}
    assert run["run"]["fields"] == {"kind": "task", "title": "Add limits", "run_now": "1"}
    assert me["run"]["fields"] == {"kind": "me", "title": "Call the bank"}
