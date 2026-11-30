"""Replying to an agent from where you see it: a session card, a Review row on Now, and
a Resume on a session that crashed, without opening its page and scrolling down."""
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
    (tmp_path / "acme").mkdir()
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")
    db.ensure_repository_for_project(conn, project["id"], str(tmp_path / "acme"))
    return project


def _finished_background_turn(tmp_path, claude_id="bg-1"):
    conn = db.get_connection()
    db.register_session(conn, claude_id, str(tmp_path / "acme"))
    db.session_heartbeat(conn, claude_id)
    db.session_stop(conn, claude_id)
    conn.execute("UPDATE sessions SET agent_kind = 'background', agent_id = 'abcd1234' WHERE claude_session_id = ?",
                 (claude_id,))
    conn.commit()
    return conn.execute("SELECT id FROM sessions WHERE claude_session_id = ?", (claude_id,)).fetchone()["id"]


def test_an_idle_background_sessions_card_has_a_reply_box(client, acme, tmp_path):
    session = _finished_background_turn(tmp_path)

    html = client.get("/projects/agents").text

    card = re.search(rf'<article[^>]*id="session-card-{session}".*?</article>', html, re.S).group(0)
    assert f'action="/sessions/{session}/continue"' in card and 'name="message"' in card


def test_a_review_row_on_now_has_a_reply_box(client, acme, tmp_path):
    session = _finished_background_turn(tmp_path)

    html = client.get("/").text

    row = re.search(r'<article class="now-row kind-review".*?</article>', html, re.S).group(0)
    assert f'action="/sessions/{session}/continue"' in row and 'name="message"' in row


def test_a_crashed_session_on_now_can_be_resumed(client, acme, tmp_path):
    conn = db.get_connection()
    db.register_session(conn, "crashed", str(tmp_path / "acme"))
    db.session_heartbeat(conn, "crashed")
    db.session_end(conn, "crashed", "process_gone_mid_turn")
    session = conn.execute("SELECT id FROM sessions WHERE claude_session_id = 'crashed'").fetchone()["id"]

    html = client.get("/").text

    row = re.search(r'<article class="now-row[^"]*"[^>]*data-key="s:crashed".*?</article>', html, re.S).group(0)
    assert f'action="/sessions/{session}/continue"' in row and ">Resume<" in row.replace(" ", "")
