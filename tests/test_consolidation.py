"""Fewer places that list the same thing: open requests live on Now, the decision log
in History, one weekly report, and Now's own project chips."""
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
    answered = db.create_decision_request(conn, project_id=project["id"], title="Pick a host", question="Which?")
    db.answer_decision_request(conn, answered, "Fly.io")
    db.create_decision_request(conn, project_id=project["id"], title="Pick a font", question="Which?")
    return {**project, "answered": answered}


def _tabs(html):
    nav = re.search(r'<nav class="project-tabs".*?</nav>', html, re.S).group(0)
    return [re.sub(r"<[^>]+>|\d+", "", t).strip() for t in re.findall(r"<a [^>]*>(.*?)</a>", nav, re.S)]


@pytest.mark.parametrize("path", ["/projects", "/projects/{pid}"])
def test_the_tabs_are_overview_work_agents_history(client, acme, path):
    assert _tabs(client.get(path.format(pid=acme["id"])).text) == ["Overview", "Work", "Agents", "History"]


@pytest.mark.parametrize("old, new", [("/projects/{pid}/decisions", "/projects/{pid}/activity#decision-log"),
                                      ("/projects/decisions", "/projects/activity#decision-log"),
                                      ("/decisions?project=acme", "/projects/{pid}/activity#decision-log")])
def test_the_decisions_tab_now_leads_to_history(client, acme, old, new):
    resp = client.get(old.format(pid=acme["id"]), follow_redirects=False)

    assert resp.status_code in (302, 303, 307) and resp.headers["location"] == new.format(pid=acme["id"])


@pytest.mark.parametrize("path", ["/projects/activity", "/projects/{pid}/activity"])
def test_history_holds_the_decision_log(client, acme, path):
    html = client.get(path.format(pid=acme["id"])).text

    log = re.search(r'<section[^>]*id="decision-log".*?</section>', html, re.S).group(0)
    assert "Pick a host" in log and "Fly.io" in log and "data-filter-list" in log


def test_the_overview_lists_what_waits_on_you_with_its_moves(client, acme):
    """Inside the project, as Now's own rows, so you don't leave it to act; Now still has
    every project's."""
    html = client.get(f"/projects/{acme['id']}").text

    line = re.search(r'<p class="work-needs-you".*?</p>', html, re.S).group(0)
    assert "1 waiting on you" in line and 'href="/?project=acme"' in line
    waiting = re.search(r'<section[^>]*id="waiting".*?</section>', html, re.S)
    assert waiting, "the overview doesn't list what waits on you"
    rows = re.findall(r'<article class="now-row[^"]*" data-key="([^"]+)"', waiting.group(0))
    assert len(rows) == 1 and "Pick a font" in waiting.group(0) and "Pick a host" not in waiting.group(0)
    assert 'name="next" value="/"' not in waiting.group(0)
    assert "now-project" not in waiting.group(0), "the project's own page repeats its name on every row"


def test_an_overview_with_nothing_waiting_lists_nothing(client, db_path):
    conn = db.get_connection()
    quiet = db.get_or_create_project(conn, "quiet")

    html = client.get(f"/projects/{quiet['id']}").text

    assert "Nothing here is waiting on you" in html and 'id="waiting"' not in html


def test_this_week_is_part_of_the_weekly_report(client, acme):
    resp = client.get("/projects/week", follow_redirects=False)
    assert resp.status_code in (302, 303, 307) and resp.headers["location"].startswith("/projects/report")

    html = client.get("/projects/report").text
    assert 'id="week-overview"' in html
    assert 'href="/projects/week"' not in client.get("/projects").text


def test_now_has_project_chips_that_narrow_it(client, acme):
    html = client.get("/").text

    chips = re.search(r'<nav class="now-projects".*?</nav>', html, re.S).group(0)
    assert 'href="/?project=acme"' in chips and "1" in chips


def test_the_shortcuts_follow_the_new_tabs(client, acme):
    html = client.get("/").text
    dialog = re.search(r'<dialog class="shortcuts".*?</dialog>', html, re.S).group(0)

    assert "Overview, Work, Agents, History" in dialog and "Decisions" not in dialog


def test_a_long_wait_list_shows_the_first_few_and_folds_the_rest(client, db_path):
    conn = db.get_connection()
    busy = db.get_or_create_project(conn, "busy")
    for n in range(11):
        db.create_decision_request(conn, project_id=busy["id"], title=f"Question {n}", question="Which?")

    html = client.get(f"/projects/{busy['id']}").text

    waiting = re.search(r'<section[^>]*id="waiting".*?</section>', html, re.S).group(0)
    shown, folded = waiting.split('<details class="disclosure overview-waiting-more"', 1)
    assert shown.count("data-now-row") == 8 and folded.count("data-now-row") == 3
    assert "3 more waiting" in folded
