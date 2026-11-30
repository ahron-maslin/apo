"""Work is the backlog: what agents have to do comes first, and what waits on you is a
line that leads to Now, with its rows folded away and Accept on each decision."""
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
    db.create_task(conn, project_id=project["id"], title="Agent work")
    decision = db.create_decision_request(conn, project_id=project["id"], title="Pick a host", question="?",
                                          recommendation="Fly.io", confidence=80)
    return {**project, "decision": decision}


@pytest.mark.parametrize("path, now", [("/projects/{pid}/work", "/?project=acme"), ("/projects/work", "/")])
def test_the_agents_backlog_comes_first_and_what_waits_on_you_leads_to_now(client, acme, path, now):
    html = client.get(path.format(pid=acme["id"])).text

    summary = re.search(r'<p class="work-needs-you".*?</p>', html, re.S).group(0)
    assert "1 waiting on you" in summary and f'href="{now}"' in summary
    assert html.index('id="work-ready"') < html.index("Pick a host")
    assert re.search(r'<details class="[^"]*work-needs-you-rows[^"]*"(?![^>]*open)', html)


def test_a_decision_row_on_work_can_be_accepted(client, acme):
    html = client.get(f"/projects/{acme['id']}/work").text

    row = re.search(r'<li[^>]*>(?:(?!</li>).)*Pick a host.*?</li>', html, re.S).group(0)
    assert f'action="/decisions/{acme["decision"]}/answer"' in row and 'value="recommendation"' in row
