"""A task, the session working on it, the session that asked, its goal and its branch
link to each other, so following a piece of work never means remembering an id."""
import json
import re
import shutil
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
def world(db_path, tmp_path):
    folder = tmp_path / "acme"
    folder.mkdir()
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")
    db.ensure_repository_for_project(conn, project["id"], str(folder))
    goal = db.create_outcome(conn, project["id"], "Launch the shop")
    task = db.create_task(conn, project_id=project["id"], title="Build checkout", outcome_id=goal)
    db.register_session(conn, "worker-0001-aaaa", str(folder))
    db.claim_task(conn, task, "worker-0001-aaaa")
    db.register_session(conn, "asker-0002-bbbb", str(folder))
    asked = db.create_decision_request(conn, project_id=project["id"], title="Which payment provider?",
                                       question="Stripe or Paddle?", origin_session_id="asker-0002-bbbb")
    ids = {r["claude_session_id"]: r["id"] for r in conn.execute("SELECT id, claude_session_id FROM sessions")}
    return {"project": project, "goal": goal, "task": task, "asked": asked,
            "worker": ids["worker-0001-aaaa"], "asker": ids["asker-0002-bbbb"], "folder": folder}


def _connections(html):
    found = re.search(r'<section[^>]*id="connections".*?</section>', html, re.S)
    assert found, "no Connections panel"
    return found.group(0)


def test_a_task_page_links_its_goal_and_the_session_working_on_it(client, world):
    panel = _connections(client.get(f"/decisions/{world['task']}").text)

    assert f'href="/outcomes/{world["goal"]}"' in panel
    assert f'href="/sessions/{world["worker"]}"' in panel


def test_a_decision_page_links_the_session_that_asked(client, world):
    panel = _connections(client.get(f"/decisions/{world['asked']}").text)

    assert f'href="/sessions/{world["asker"]}"' in panel


def _asker_chip(panel):
    found = re.search(r'<dt>Asked by</dt><dd>(.*?)</dd>', panel, re.S)
    assert found, "no Asked by row"
    return found.group(1)


def test_an_answered_decision_says_which_other_item_its_asker_now_waits_on(client, world):
    conn = db.get_connection()
    db.answer_decision_request(conn, world["asked"], "Stripe.")
    later = db.create_decision_request(conn, project_id=world["project"]["id"], title="Which currency first?",
                                       question="USD or EUR?", origin_session_id="asker-0002-bbbb")

    chip = _asker_chip(_connections(client.get(f"/decisions/{world['asked']}").text))

    assert f'href="/decisions/{later}"' in chip
    assert f"#{later:04d}" in chip


def test_the_item_its_asker_waits_on_does_not_link_to_itself(client, world):
    chip = _asker_chip(_connections(client.get(f"/decisions/{world['asked']}").text))

    assert "Needs decision" in chip
    assert f'href="/decisions/{world["asked"]}"' not in chip


def test_a_session_page_links_its_task_and_what_it_asked(client, world):
    worker = _connections(client.get(f"/sessions/{world['worker']}").text)
    asker = _connections(client.get(f"/sessions/{world['asker']}").text)

    assert f'href="/decisions/{world["task"]}"' in worker and f'href="/outcomes/{world["goal"]}"' in worker
    assert f'href="/decisions/{world["asked"]}"' in asker


def test_a_session_page_lists_finished_work_by_number_only(client, world):
    conn = db.get_connection()
    db.complete_task(conn, world["task"], note="Built it")
    open_task = db.create_task(conn, project_id=world["project"]["id"], title="Write the receipts email")
    db.claim_task(conn, open_task, "worker-0001-aaaa")

    worker = _connections(client.get(f"/sessions/{world['worker']}").text)

    assert "Write the receipts email" in worker
    assert f'href="/decisions/{world["task"]}"' in worker
    assert "Build checkout" not in re.sub(r'title="[^"]*"', "", worker)


def test_reply_comes_before_the_conversation_on_a_session_page(client, world):
    html = client.get(f"/sessions/{world['worker']}").text

    assert html.index('id="continue"') < html.index('id="conversation-heading"')


def test_a_live_background_session_is_attached_to_not_resumed(client, world):
    conn = db.get_connection()
    conn.execute("UPDATE sessions SET agent_kind = 'background', agent_id = 'abcd1234' WHERE id = ?", (world["worker"],))
    conn.commit()

    html = client.get(f"/sessions/{world['worker']}").text
    assert "claude attach abcd1234" in html and "--resume worker-0001-aaaa" not in html

    conn.execute("UPDATE sessions SET status = 'ended' WHERE id = ?", (world["worker"],))
    conn.commit()
    assert "--resume worker-0001-aaaa" in client.get(f"/sessions/{world['worker']}").text


def test_session_links_go_to_the_session_page(client, world):
    sessions = client.get("/api/palette").json()["sessions"]

    assert {s["href"] for s in sessions} >= {f"/sessions/{world['worker']}", f"/sessions/{world['asker']}"}
    assert not any("#session-card-" in s["href"] for s in sessions)
    for path in ("/", f"/outcomes/{world['goal']}", "/projects/week"):
        assert "agents#session-card-" not in client.get(path).text, path


def test_palette_sessions_can_be_found_by_their_id(client, world):
    sessions = client.get("/api/palette").json()["sessions"]

    worker = next(s for s in sessions if s["href"] == f"/sessions/{world['worker']}")
    assert "worker-0" in worker["ids"]


def test_search_finds_any_item_by_number_and_a_session_by_its_id(client, world):
    db.complete_task(db.get_connection(), world["task"], note="Done")

    by_number = client.get("/search", params={"q": f"#{world['task']}"}).text
    by_session = client.get("/search", params={"q": "asker-00"}).text

    assert f'href="/decisions/{world["task"]}"' in by_number
    assert f'href="/sessions/{world["asker"]}"' in by_session


PALETTE = str(Path(__file__).resolve().parent.parent / "src" / "apo" / "web" / "static" / "palette.js")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_palette_opens_any_item_number_and_finds_sessions_by_id():
    data = {"pages": [], "projects": [], "requests": [{"id": 12, "title": "Pick a queue", "kind": "decision",
                                                         "project": "acme", "options": [], "recommendation": None}],
            "sessions": [{"title": "Webhook handler", "project": "acme", "status": "Running",
                          "href": "/sessions/3", "ids": "5f2c91aa-0b1e 77c0ffee"}]}
    script = (f"const P = require({json.dumps(PALETTE)}); const d = {json.dumps(data)};"
              "console.log(JSON.stringify([P.search('#447', d), P.search('5f2c91', d), P.search('77c0ff', d)]));")
    closed, by_session_id, by_agent_id = json.loads(
        subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)

    assert closed[0]["href"] == "/decisions/447"
    assert by_session_id[0]["href"] == "/sessions/3" and by_agent_id[0]["href"] == "/sessions/3"
