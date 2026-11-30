"""Now reads at a glance: chips jump to each lane, and what has waited on you for weeks
folds into Stale instead of pushing today's items off the screen."""
import re
from datetime import datetime, timedelta, timezone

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
    fresh = db.create_decision_request(conn, project_id=project["id"], title="Fresh question", question="?")
    old = db.create_decision_request(conn, project_id=project["id"], title="Ancient question", question="?")
    long_ago = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    conn.execute("UPDATE decision_requests SET created_at = ? WHERE id = ?", (long_ago, old))
    conn.commit()
    return {"fresh": fresh, "old": old}


def test_chips_jump_to_each_lane(client, acme):
    html = client.get("/").text

    chips = re.search(r'<nav class="now-lanes".*?</nav>', html, re.S).group(0)
    assert 'href="#lane-your_move"' in chips and 'id="lane-your_move"' in html


def test_what_has_waited_for_weeks_folds_into_stale(client, acme):
    html = client.get("/").text

    lane = re.search(r'<section class="section now-lane lane-your_move".*?</section>', html, re.S).group(0)
    stale = re.search(r'<details class="now-stale.*?</details>', lane, re.S).group(0)
    assert "Ancient question" in stale and "Fresh question" not in stale
    assert "Fresh question" in lane
