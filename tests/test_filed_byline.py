"""An item's page says, right under its title, who filed it and exactly when — a date
and a clock time, not only "2h ago" further down."""
import re

import pytest
from fastapi.testclient import TestClient

from apo import db


@pytest.fixture
def client(db_path):
    from apo.web import app

    return TestClient(app.app)


@pytest.fixture
def acme(db_path, tmp_path):
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")
    db.ensure_repository_for_project(conn, project["id"], str(tmp_path))
    return project


def _filed_at(item_id, iso_ts):
    conn = db.get_connection()
    conn.execute("UPDATE decision_requests SET created_at = ? WHERE id = ?", (iso_ts, item_id))
    conn.commit()


def _byline(html):
    found = re.search(r'<p class="detail-byline[^"]*">(.*?)</p>', html, re.S)
    assert found, "no byline under the title"
    return found.group(1)


def test_a_task_you_added_says_so_with_its_date_and_time(client, acme, local_zone):
    local_zone("Asia/Jerusalem")
    task = db.create_task(db.get_connection(), project_id=acme["id"], title="Add dates to tasks")
    _filed_at(task, "2026-03-05T09:07:00+00:00")

    byline = _byline(client.get(f"/decisions/{task}").text)

    assert "Added by you" in byline
    assert re.search(r'<time datetime="2026-03-05T09:07:00\+00:00"[^>]*>Thu Mar 5, 2026 at 11:07</time>', byline)


def test_an_item_a_session_filed_names_that_session(client, acme, tmp_path):
    conn = db.get_connection()
    db.register_session(conn, "asker-0002-bbbb", str(tmp_path))
    session = conn.execute("SELECT id FROM sessions WHERE claude_session_id = 'asker-0002-bbbb'").fetchone()["id"]
    item = db.create_decision_request(conn, project_id=acme["id"], title="Which payment provider?",
                                      question="Stripe or Paddle?", origin_session_id="asker-0002-bbbb")

    byline = _byline(client.get(f"/decisions/{item}").text)

    assert "Filed by" in byline and f'href="/sessions/{session}"' in byline
    assert "<time" in byline


def test_an_agent_item_with_no_known_session_still_says_who_and_when(client, acme):
    item = db.create_decision_request(db.get_connection(), project_id=acme["id"], title="Pick a queue",
                                      question="SQS or Redis?")

    byline = _byline(client.get(f"/decisions/{item}").text)

    assert "Filed by an agent" in byline and "<time" in byline


def test_the_byline_sits_between_the_title_and_the_summary(client, acme):
    item = db.create_decision_request(db.get_connection(), project_id=acme["id"], title="Pick a queue",
                                      question="SQS or Redis?", summary="Exports need a queue.")

    html = client.get(f"/decisions/{item}").text

    assert html.index('class="detail-title"') < html.index('class="detail-byline') < html.index("Exports need a queue.")
