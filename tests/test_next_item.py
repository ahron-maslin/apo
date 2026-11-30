"""Answering an item opened from Now goes on to the next item on Now, so working
through the queue is open, answer, open, answer, without finding your place again."""
import re

import pytest
from fastapi.testclient import TestClient

from apo import db


@pytest.fixture
def client(db_path):
    from apo.web import app

    return TestClient(app.app)


@pytest.fixture
def queue(db_path, tmp_path):
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")
    db.ensure_repository_for_project(conn, project["id"], str(tmp_path))
    for title in ("Pick a queue", "Pick a host", "Pick a font"):
        db.create_decision_request(conn, project_id=project["id"], title=title, question=f"{title}?")
    lanes = db.now_queue(conn)
    return [i["decision"]["id"] for lane in ("problems", "your_move", "asks") for i in lanes[lane] if i.get("decision")]


def test_now_links_items_as_opened_from_now(client, queue):
    html = client.get("/").text

    assert all(f'href="/decisions/{i}?from=now"' in html for i in queue)


def test_an_item_opened_from_now_leads_back_to_now_and_on_to_the_next(client, queue):
    first, second = queue[0], queue[1]

    html = client.get(f"/decisions/{first}", params={"from": "now"}).text

    crumbs = re.search(r'<nav class="breadcrumb".*?</nav>', html, re.S).group(0)
    assert 'href="/"' in crumbs and ">Now<" in crumbs
    assert f'href="/decisions/{second}?from=now"' in html
    assert f'name="next" value="/decisions/{second}?from=now"' in html


def test_after_the_last_item_answering_goes_back_to_now(client, queue):
    html = client.get(f"/decisions/{queue[-1]}", params={"from": "now"}).text

    assert 'name="next" value="/"' in html


def test_an_item_opened_from_elsewhere_stays_put_after_answering(client, queue):
    html = client.get(f"/decisions/{queue[0]}").text

    assert "?from=now" not in html
