"""Accept in bulk at the confidence you choose, never below reversible-and-picked."""
import re

import pytest
from fastapi.testclient import TestClient

from apo import db


@pytest.fixture
def client(db_path):
    from apo.web import app

    return TestClient(app.app)


@pytest.fixture
def unsure(db_path, tmp_path):
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")
    db.ensure_repository_for_project(conn, project["id"], str(tmp_path))
    return db.create_decision_request(conn, project_id=project["id"], title="Cache size", question="?",
                                      options=[{"label": "64 MB", "reversible": True}, {"label": "1 GB", "reversible": True}],
                                      recommended_option=0, confidence=70)


def test_the_threshold_can_be_lowered_on_the_page(client, unsure):
    assert "Cache size" not in client.get("/accept").text

    page = client.get("/accept", params={"min": 70}).text

    assert "Cache size" in page and 'href="/accept?min=70"' in page
    assert re.search(r'<input type="hidden" name="min" value="70">', page)


def test_accepting_at_a_lower_threshold_only_takes_what_qualifies(client, unsure):
    client.post("/accept", data={"ids": [unsure], "min": "70"})

    assert db.get_decision_request(db.get_connection(), unsure)["status"] == "answered"


def test_the_threshold_never_goes_below_its_floor(client, unsure):
    page = client.get("/accept", params={"min": 5}).text

    assert "Cache size" in page and re.search(r'<input type="hidden" name="min" value="50">', page)
