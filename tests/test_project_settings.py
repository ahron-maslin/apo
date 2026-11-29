"""A project's settings live behind the gear in its header: the purpose, status and
priority, how agents may work, its folders, Goals from Linear, and renaming, merging
and archiving. The project's own pages keep the work."""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apo import db


@pytest.fixture
def client(db_path):
    from apo.web import app

    return TestClient(app.app)


@pytest.fixture
def acme(db_path):
    folder = Path.home() / "projects" / "acme"
    folder.mkdir(parents=True)
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "acme")
    db.ensure_repository_for_project(conn, project["id"], str(folder))
    db.get_or_create_project(conn, "globex")
    return project


SETTINGS_FORMS = ("brief", "status", "autonomy", "rules", "rename", "merge", "archive")


def _actions(html, pid):
    return {a for a in SETTINGS_FORMS if f'action="/projects/{pid}/{a}"' in html}


def test_the_settings_page_holds_the_projects_configuration(client, acme):
    pid = acme["id"]

    html = client.get(f"/projects/{pid}/settings").text

    assert _actions(html, pid) == set(SETTINGS_FORMS)
    assert "~/projects/acme" in html and "default" in html
    assert re.search(r'action="/projects/%d/archive"[^>]*data-confirm=' % pid, html)


def test_the_project_pages_keep_the_work_and_drop_the_configuration(client, acme):
    pid = acme["id"]

    for tab in ("", "/work", "/decisions", "/agents", "/activity"):
        html = client.get(f"/projects/{pid}{tab}").text
        assert f'href="/projects/{pid}/settings"' in html, tab
        assert not _actions(html, pid) - {"rules"}, tab
    assert "Status and priority" not in client.get(f"/projects/{pid}").text


def test_the_header_shows_the_purpose_or_asks_for_one(client, acme):
    pid = acme["id"]
    assert "No purpose yet" in client.get(f"/projects/{pid}/work").text

    db.set_project_brief(db.get_connection(), pid, goal="Sell anvils online", links="Shop https://example.com")

    html = client.get(f"/projects/{pid}/work").text
    assert "Sell anvils online" in html and 'href="https://example.com"' in html and "No purpose yet" not in html


@pytest.mark.parametrize("path, data", [
    ("brief", {"goal": "Sell anvils"}),
    ("status", {"status": "at_risk", "priority": "hot"}),
    ("autonomy", {"autonomy": "edits"}),
    ("rules", {"text": "Use Postgres"}),
    ("linear-goals", {"enabled": "1"}),
    ("rename", {"name": "acme corp"}),
])
def test_saving_a_setting_comes_back_to_settings(client, acme, path, data):
    resp = client.post(f"/projects/{acme['id']}/{path}", data=data, follow_redirects=False)

    assert resp.status_code == 303 and resp.headers["location"].startswith(f"/projects/{acme['id']}/settings")


def test_retiring_a_rule_comes_back_to_settings(client, acme):
    rule = db.add_standing_rule(db.get_connection(), acme["id"], "Use Postgres")

    resp = client.post(f"/projects/{acme['id']}/rules/{rule}/retire", follow_redirects=False)

    assert resp.headers["location"].startswith(f"/projects/{acme['id']}/settings")


def test_moving_between_projects_from_settings_stays_on_settings(client, acme):
    globex = db.find_project(db.get_connection(), "globex")

    html = client.get(f"/projects/{acme['id']}/settings").text

    assert f'href="/projects/{globex["id"]}/settings"' in html
    assert 'href="/projects"' in html


def _acme_folder(acme):
    return db.project_repositories(db.get_connection(), acme["id"])[0]


def test_a_folder_that_moved_can_be_pointed_at_its_new_path(client, acme):
    folder = _acme_folder(acme)
    old = Path(folder["local_path"])
    new = old.parent / "acme-shop"
    old.rename(new)

    html = client.get(f"/projects/{acme['id']}/settings").text
    action = f'action="/projects/{acme["id"]}/folders/{folder["id"]}/path"'
    form = re.search(rf'<form[^>]*{re.escape(action)}.*?</form>', html, re.S)
    assert form and 'name="path"' in form.group(0)
    assert "Not found on disk" in html

    resp = client.post(f"/projects/{acme['id']}/folders/{folder['id']}/path", data={"path": str(new)},
                       follow_redirects=False)

    assert resp.status_code == 303 and resp.headers["location"] == f"/projects/{acme['id']}/settings#folders"
    moved = db.get_repository(db.get_connection(), folder["id"])
    assert moved["local_path"] == str(new) and moved["name"] == "acme-shop"
    assert (new / ".claude" / "decisions" / "INDEX.md").exists()
    assert not old.exists()
    assert "Not found on disk" not in client.get(f"/projects/{acme['id']}/settings").text


def test_a_bad_new_path_comes_back_with_the_reason(client, acme):
    folder = _acme_folder(acme)

    resp = client.post(f"/projects/{acme['id']}/folders/{folder['id']}/path",
                       data={"path": str(Path.home() / "nowhere")}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"].startswith(f"/projects/{acme['id']}/settings?error=")
    assert db.get_repository(db.get_connection(), folder["id"])["local_path"] == folder["local_path"]


def test_another_projects_folder_cant_be_moved_from_here(client, acme):
    globex = db.find_project(db.get_connection(), "globex")
    folder = _acme_folder(acme)

    resp = client.post(f"/projects/{globex['id']}/folders/{folder['id']}/path",
                       data={"path": str(Path.home())}, follow_redirects=False)

    assert resp.status_code == 303 and "error=" in resp.headers["location"]
    assert db.get_repository(db.get_connection(), folder["id"])["local_path"] == folder["local_path"]


# --- Audit: merging, and hints that follow the choice ---


def _section(html, section_id):
    return re.search(rf'<section[^>]*id="{section_id}".*?</section>', html, re.S).group(0)


def test_merging_starts_with_no_project_chosen(client, acme):
    html = client.get(f"/projects/{acme['id']}/settings").text

    picker = re.search(r'<select[^>]*name="into"[^>]*>(.*?)</select>', html, re.S)
    assert "required" in picker.group(0).split(">")[0]
    options = re.findall(r"<option[^>]*>", picker.group(1))
    assert options[0].startswith('<option value=""')
    assert all("selected" not in o for o in options[1:])


def test_merging_has_its_own_section_apart_from_the_name(client, acme):
    html = client.get(f"/projects/{acme['id']}/settings").text

    assert f'action="/projects/{acme["id"]}/merge"' in _section(html, "merge")
    assert "/merge" not in _section(html, "name")


@pytest.mark.parametrize("into", ["", "no-such-project", "acme"])
def test_a_merge_that_cant_happen_comes_back_with_the_reason(client, acme, into):
    resp = client.post(f"/projects/{acme['id']}/merge", data={"into": into}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"].startswith(f"/projects/{acme['id']}/settings?error=")
    assert db.get_project_name(db.get_connection(), acme["id"]) == "acme"


@pytest.mark.parametrize("select_id, hint_id, values", [
    ("priority-select", "priority-hint", ("hot", "normal", "background")),
    ("autonomy-select", "autonomy-hint", ("ask", "edits", "plan")),
])
def test_each_choices_hint_is_on_the_page_for_the_hint_to_follow_it(client, acme, select_id, hint_id, values):
    import html as html_lib
    import json

    page = client.get(f"/projects/{acme['id']}/settings").text

    select = re.search(rf'<select[^>]*id="{select_id}"[^>]*>', page).group(0)
    assert f'aria-describedby="{hint_id}"' in select
    hints = json.loads(html_lib.unescape(re.search(r"data-hints='([^']*)'", select).group(1)))
    assert set(hints) == set(values) and all(hints.values())
    assert f'id="{hint_id}"' in page


def test_merging_a_project_with_standing_rules_carries_them_over(client, acme):
    conn = db.get_connection()
    globex = db.find_project(conn, "globex")
    db.add_standing_rule(conn, acme["id"], "Use Postgres")

    resp = client.post(f"/projects/{acme['id']}/merge", data={"into": "globex"}, follow_redirects=False)

    assert resp.status_code == 303 and resp.headers["location"] == f"/projects/{globex['id']}"
    assert [r["text"] for r in db.list_standing_rules(db.get_connection(), globex["id"])] == ["Use Postgres"]
