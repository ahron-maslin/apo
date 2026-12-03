"""A goal's page leads with what's left: open steps, then Add a step, with done and
cancelled steps folded behind a count."""
import re

import pytest
from fastapi.testclient import TestClient

from apo import db


@pytest.fixture
def client(db_path):
    from apo.web import app

    return TestClient(app.app)


def test_done_steps_fold_away_below_add_a_step(client, db_path, tmp_path):
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")
    db.ensure_repository_for_project(conn, project["id"], str(tmp_path))
    goal = db.create_outcome(conn, project["id"], "Launch")
    for title in ("Buy the domain", "Set up DNS"):
        db.complete_step(conn, db.add_step(conn, goal, title, "me"), by="human")
    db.add_step(conn, goal, "Write the launch post", "me")

    html = client.get(f"/outcomes/{goal}").text

    done = re.search(r'<details class="steps-done.*?</details>', html, re.S).group(0)
    assert "2 done" in done and "Buy the domain" in done and "Set up DNS" in done
    assert html.index("Write the launch post") < html.index('id="add-step-heading"') < html.index('class="steps-done')


def test_a_goal_with_every_step_closed_says_so_across_the_row(client, db_path, tmp_path):
    from pathlib import Path

    from apo.web import app
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")
    db.ensure_repository_for_project(conn, project["id"], str(tmp_path))
    goal = db.create_outcome(conn, project["id"], "Launch")
    db.complete_step(conn, db.add_step(conn, goal, "Buy the domain", "me"), by="human")

    html = client.get(f"/outcomes/{goal}").text

    assert re.search(r'<li class="step step-empty[^"]*">Every step is closed.</li>', html)
    css = (Path(app.__file__).parent / "static" / "app.css").read_text()
    assert re.search(r"\.step-empty\s*\{[^}]*display:\s*block", css)
