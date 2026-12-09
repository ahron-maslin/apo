"""Where a piece of work is between done and live: Done → Merged → Released → Live.
Each item whose work is on a branch shows its trail, with the next stop as a button;
apo records each merge of an item's branch and which items each release shipped, so
the trail rests on facts rather than guesses. The Overview shows the same stages for
the whole project, and a finished session's branch can be approved and merged in one
click. apo never runs tests on a merge: whether merged work works is on whoever
merges it, and the merge buttons say so."""
import re
import subprocess

import pytest
from fastapi.testclient import TestClient

from apo import db, release_runner

RECIPE = '''
test = "test -f ok.txt"

[version]
files = [{ path = "thing/__init__.py", pattern = '__version__ = "{version}"' }]
'''

YOUR_CALL = "doesn't run your tests"


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "Claude")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "claude@example.com")


@pytest.fixture
def client(db_path):
    from apo.web import app

    return TestClient(app.app)


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, message, **files):
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _branch(repo, name, **files):
    worktree = repo.parent / f"wt-{name}"
    _git(repo, "worktree", "add", "-q", "-b", name, str(worktree), "main")
    _commit(worktree, f"Work on {name}", **files)
    return worktree


@pytest.fixture
def world(db_path, tmp_path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    repo = tmp_path / "thing"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "remote", "add", "origin", str(origin))
    _commit(repo, "Start", **{".gitignore": ".claude/decisions/\n", ".apo/release.toml": RECIPE, "thing/__init__.py": '__version__ = "0.1.0"\n', "ok.txt": "ok\n"})
    _git(repo, "tag", "-a", "v0.1.0", "-m", "0.1.0")
    _git(repo, "push", "-q", "origin", "main", "v0.1.0")
    conn = db.get_connection()
    project = db.get_or_create_project(conn, "thing")
    folder = db.ensure_repository_for_project(conn, project["id"], str(repo))
    widget = db.create_task(conn, project_id=project["id"], title="Add the widget")
    _commit(repo, f"Add the widget (#{widget})", **{"widget.txt": "w\n"})
    return {"repo": repo, "origin": origin, "project": project["id"], "folder": folder, "widget": widget}


def _finished_on(world, branch, title):
    _branch(world["repo"], branch, **{f"{branch}.txt": "f\n"})
    conn = db.get_connection()
    task = db.create_task(conn, project_id=world["project"], title=title, detail="d", repository_id=world["folder"])
    db.complete_task(conn, task, note="Done", branch=branch)
    return task


def _merge(client, task):
    resp = client.post(f"/decisions/{task}/merge", follow_redirects=False)
    assert resp.status_code == 303 and "merge_error" not in resp.headers["location"], resp.headers["location"]


def _release(world, **kw):
    conn = db.get_connection()
    release_id = release_runner.create(conn, world["project"], world["folder"], **kw)
    release_runner.run(release_id)
    row = db.get_release(db.get_connection(), release_id)
    assert row["status"] == "done", row["error"]
    return row


def _trail(html):
    match = re.search(r'<ol class="trail".*?</ol>', html, re.S)
    return match.group(0) if match else None


def _stops(html):
    trail = _trail(html)
    if trail is None:
        return None
    return {m.group(2): m.group(1) for m in re.finditer(r'<li class="trail-stop is-(\w+)" data-stop="(\w+)"', trail)}


def _stop(html, key):
    return re.search(rf'<li class="trail-stop[^"]*" data-stop="{key}".*?</li>', _trail(html), re.S).group(0)


def _pushed_release(world, items, status, verified=False):
    conn = db.get_connection()
    steps = [{"key": k, "label": k, "status": "done", "detail": None} for k in ("check", "prepare", "test", "update", "tag", "push")]
    steps.append({"key": "verify", "label": "Confirm it landed", "status": "done" if verified else
                  ("failed" if status == "failed" else "pending"), "detail": None})
    release_id = db.create_release(conn, world["project"], world["folder"], "patch", "0.1.0", "0.1.1", "v0.1.1", steps=steps)
    db.update_release(conn, release_id, status=status, finished_at="2026-12-09T10:00:00+00:00",
                      error="It didn't land." if status == "failed" else None)
    db.add_release_items(conn, release_id, items)
    return release_id


# Recording what happened


def test_merging_an_items_branch_from_its_page_records_the_merge(client, world):
    task = _finished_on(world, "feature", "The feature")
    tip = _git(world["repo"], "rev-parse", "feature")

    _merge(client, task)

    merged = db.item_merge_record(db.get_connection(), task)
    assert merged["branch"] == "feature" and merged["into_branch"] == "main"
    assert merged["commit_sha"] == tip and merged["merged_at"]


def test_merging_from_the_overview_records_the_items_merge(client, world):
    task = _finished_on(world, "feature", "The feature")

    client.post(f"/projects/{world['project']}/branches/merge",
                data={"repository": world["folder"], "branch": "feature"}, follow_redirects=False)

    assert db.item_merge_record(db.get_connection(), task)["branch"] == "feature"


def test_a_release_records_what_it_ships_and_the_branches_it_merges(world):
    task = _finished_on(world, "feature", "The feature")

    row = _release(world, branches=["feature"])

    conn = db.get_connection()
    assert {i["id"] for i in db.release_items(conn, row["id"])} == {world["widget"], task}
    assert db.item_merge_record(conn, task)["branch"] == "feature"


def test_work_merged_without_a_merge_commit_still_ships_with_the_release(client, world):
    """A fast-forward merge leaves no "Merge branch" commit and the work's own commits
    don't name the item, so only the recorded merge says it's in."""
    task = _finished_on(world, "feature", "The feature")
    _merge(client, task)

    row = _release(world)

    assert task in {i["id"] for i in db.release_items(db.get_connection(), row["id"])}
    assert f"(#{task})" in row["notes"]


# The trail on the item's page


def test_finished_work_on_a_branch_shows_its_trail_with_merging_next(client, world):
    task = _finished_on(world, "feature", "The feature")

    html = client.get(f"/decisions/{task}").text

    assert _stops(html) == {"done": "done", "merged": "next", "released": "pending"}
    merged = _stop(html, "merged")
    assert f'action="/decisions/{task}/merge"' in merged
    assert YOUR_CALL in merged


def test_merged_work_not_yet_released_offers_the_release(client, world):
    task = _finished_on(world, "feature", "The feature")
    tip = _git(world["repo"], "rev-parse", "feature")
    _merge(client, task)

    html = client.get(f"/decisions/{task}").text

    assert _stops(html) == {"done": "done", "merged": "done", "released": "next"}
    assert tip[:7] in _stop(html, "merged")
    released = _stop(html, "released")
    assert f'href="/projects/{world["project"]}/release?folder={world["folder"]}"' in released
    assert "1 other item waiting" in released


def test_released_work_links_its_release(client, world):
    task = _finished_on(world, "feature", "The feature")
    _merge(client, task)
    row = _release(world)

    html = client.get(f"/decisions/{task}").text

    assert _stops(html) == {"done": "done", "merged": "done", "released": "done"}
    released = _stop(html, "released")
    assert f'href="/releases/{row["id"]}"' in released and "0.1.1" in released


def test_live_shows_where_the_release_could_check_it_landed(client, world):
    task = _finished_on(world, "feature", "The feature")
    _merge(client, task)
    release_id = _pushed_release(world, [task], "done", verified=True)

    html = client.get(f"/decisions/{task}").text

    assert _stops(html) == {"done": "done", "merged": "done", "released": "done", "live": "done"}
    assert f'href="/releases/{release_id}"' in _stop(html, "live")


def test_a_release_that_stopped_shows_on_the_trail_with_retry(client, world):
    task = _finished_on(world, "feature", "The feature")
    _merge(client, task)
    release_id = _pushed_release(world, [task], "failed")

    html = client.get(f"/decisions/{task}").text

    assert _stops(html)["released"] == "failed"
    assert f'action="/releases/{release_id}/retry"' in _stop(html, "released")


def test_work_released_before_apo_recorded_releases_is_found_by_its_tag(client, world):
    task = _finished_on(world, "feature", "The feature")
    _merge(client, task)
    _git(world["repo"], "tag", "-a", "v0.1.1", "-m", "0.1.1", "main")

    html = client.get(f"/decisions/{task}").text

    assert _stops(html)["released"] == "done" and "v0.1.1" in _stop(html, "released")


def test_an_item_whose_work_isnt_on_a_branch_has_no_trail(client, world):
    conn = db.get_connection()
    task = db.create_task(conn, project_id=world["project"], title="Just a note", repository_id=world["folder"])
    db.complete_task(conn, task, note="Done")

    assert _stops(client.get(f"/decisions/{task}").text) is None


# The release page


def test_merge_first_lists_the_work_with_its_branch_as_detail(client, world):
    _finished_on(world, "feature", "The feature")

    html = client.get(f"/projects/{world['project']}/release?folder={world['folder']}").text

    entry = re.search(r'<input type="checkbox" name="branches" value="feature"[^>]*>(.*?)</li>', html, re.S).group(1)
    assert entry.index("The feature") < entry.index("<code>feature</code>")


def test_a_release_lists_the_work_it_shipped(client, world):
    row = _release(world)

    html = client.get(f"/releases/{row['id']}").text

    shipped = re.search(r'<section[^>]*id="release-items".*?</section>', html, re.S)
    assert shipped and f'href="/decisions/{world["widget"]}"' in shipped.group(0)


# The Overview


def test_the_overview_shows_shipping_in_stage_order(client, world):
    _finished_on(world, "feature", "The feature")

    html = client.get(f"/projects/{world['project']}").text

    shipping = re.search(r'<section[^>]*id="shipping".*?</section>', html, re.S)
    assert shipping, "the Overview has no Shipping section"
    text = shipping.group(0)
    assert text.index("Waiting to merge") < text.index("Merged, not released") < text.index("Release…")
    assert 'id="ready-to-merge"' in text and "<code>feature</code>" in text
    assert f'href="/decisions/{world["widget"]}' in text
    assert YOUR_CALL in text


# Looks good, merge


def _finished_session(world, branch):
    worktree = _branch(world["repo"], branch, **{f"{branch}.txt": "f\n"})
    conn = db.get_connection()
    db.register_session(conn, f"agent-{branch}", str(worktree))
    db.session_heartbeat(conn, f"agent-{branch}")
    db.session_stop(conn, f"agent-{branch}")
    return db.get_session(conn, f"agent-{branch}")


def _now_row(html, key):
    match = re.search(rf'<article[^>]*data-key="{re.escape(key)}".*?</article>', html, re.S)
    return match.group(0) if match else None


def test_a_finished_session_with_unmerged_work_offers_looks_good_merge(client, world):
    session = _finished_session(world, "feature")

    row = _now_row(client.get("/").text, "v:agent-feature")

    assert row and f'action="/sessions/{session["id"]}/looks-good"' in row
    assert 'value="feature"' in row and YOUR_CALL in row


def test_looks_good_merge_merges_the_branch_and_marks_it_reviewed(client, world):
    session = _finished_session(world, "feature")

    resp = client.post(f"/sessions/{session['id']}/looks-good",
                       data={"repository": world["folder"], "branch": "feature", "next": "/"}, follow_redirects=False)

    assert resp.status_code == 303 and "merge_error" not in resp.headers["location"]
    assert "feature.txt" in _git(world["repo"], "ls-tree", "--name-only", "main")
    assert "v:agent-feature" not in [i["key"] for i in db.now_queue(db.get_connection())["review"]]


def test_looks_good_merge_that_conflicts_leaves_it_up_for_review(client, world):
    worktree = world["repo"].parent / "wt-clash"
    _git(world["repo"], "worktree", "add", "-q", "-b", "clash", str(worktree), "main")
    _commit(worktree, "Theirs", **{"widget.txt": "theirs\n"})
    _commit(world["repo"], "Ours", **{"widget.txt": "ours\n"})
    conn = db.get_connection()
    db.register_session(conn, "agent-clash", str(worktree))
    db.session_heartbeat(conn, "agent-clash")
    db.session_stop(conn, "agent-clash")
    session = db.get_session(conn, "agent-clash")

    resp = client.post(f"/sessions/{session['id']}/looks-good",
                       data={"repository": world["folder"], "branch": "clash", "next": "/"}, follow_redirects=False)

    assert "merge_error" in resp.headers["location"]
    assert "v:agent-clash" in [i["key"] for i in db.now_queue(db.get_connection())["review"]]


# Saying whose call a merge is


def test_the_merge_buttons_say_apo_doesnt_test_the_merge(client, world):
    _finished_on(world, "feature", "The feature")

    now = client.get("/").text
    land = _now_row(now, f"land:{world['project']}:feature")

    assert land and YOUR_CALL in land
