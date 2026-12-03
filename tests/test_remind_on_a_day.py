"""Reminders: something for you that stays out of sight until a day you pick. It is
snooze with a date — a "Me" item snoozed until 9:00 that day — so it waits under
Snoozed on Now and comes back to Your move (and notifies) like any snooze ending."""
from datetime import date, datetime, timedelta, timezone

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


def _in_days(n):
    return (datetime.now().astimezone().date() + timedelta(days=n)).isoformat()


def _keys(items):
    return [i["key"] for i in items]


def test_a_day_means_nine_in_the_morning_that_day():
    now = datetime(2026, 10, 7, 14, 30).astimezone()

    until = datetime.fromisoformat(db.snooze_date_until("2026-10-20", now=now)).astimezone(now.tzinfo)

    assert (until.date(), until.hour, until.minute) == (date(2026, 10, 20), 9, 0)


def test_the_morning_keeps_its_local_time_across_a_clock_change(local_zone):
    zone = local_zone("Europe/Berlin")
    now = datetime(2026, 10, 20, 12, 0, tzinfo=zone)

    until = datetime.fromisoformat(db.snooze_date_until("2026-10-30", now=now))

    assert until.astimezone(zone).replace(tzinfo=None) == datetime(2026, 10, 30, 9, 0)


@pytest.mark.parametrize("day", ["2026-10-07", "2026-10-01", "next tuesday", ""])
def test_today_a_past_day_or_not_a_date_is_refused(day):
    with pytest.raises(ValueError):
        db.snooze_date_until(day, now=datetime(2026, 10, 7, 8, 0).astimezone())


def test_something_for_me_with_a_day_waits_under_snoozed_then_comes_back(acme):
    conn = db.get_connection()

    item_id = db.add_work(conn, acme["id"], "me", "Renew the domain", remind_on=_in_days(3))

    item = db.get_decision_request(conn, item_id)
    until = datetime.fromisoformat(item["snoozed_until"]).astimezone()
    assert (until.date().isoformat(), until.hour) == (_in_days(3), 9)
    queue = db.now_queue(conn)
    assert f"r:{item_id}" not in _keys(queue["your_move"])
    assert _keys(queue["snoozed"]) == [f"r:{item_id}"]

    conn.execute("UPDATE decision_requests SET snoozed_until = ? WHERE id = ?",
                 ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), item_id))
    conn.commit()
    assert f"r:{item_id}" in _keys(db.now_queue(conn)["your_move"])


def test_a_woken_reminder_notifies(acme):
    conn = db.get_connection()
    item_id = db.add_work(conn, acme["id"], "me", "Renew the domain", remind_on=_in_days(3))
    conn.execute("UPDATE decision_requests SET created_at = ? WHERE id = ?",
                 ((datetime.now(timezone.utc) - timedelta(days=3)).isoformat(), item_id))
    conn.commit()
    assert db.notifications_due(conn)["notify"] == []

    conn.execute("UPDATE decision_requests SET snoozed_until = ? WHERE id = ?",
                 ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), item_id))
    conn.commit()
    noon = datetime.now(timezone.utc).astimezone().replace(hour=12).astimezone(timezone.utc)
    assert [n["key"] for n in db.notifications_due(conn, now=noon)["notify"]] == [f"r:{item_id}"]


@pytest.mark.parametrize("kind", ["task", "bug"])
def test_only_your_own_items_wait_for_a_day(acme, kind):
    conn = db.get_connection()

    with pytest.raises(ValueError):
        db.add_work(conn, acme["id"], kind, "Add rate limiting", remind_on=_in_days(3))

    assert conn.execute("SELECT COUNT(*) FROM decision_requests").fetchone()[0] == 0


def test_a_reminder_for_a_day_already_here_writes_nothing(acme):
    conn = db.get_connection()

    with pytest.raises(ValueError):
        db.add_work(conn, acme["id"], "me", "Renew the domain", remind_on=_in_days(0))

    assert conn.execute("SELECT COUNT(*) FROM decision_requests").fetchone()[0] == 0


def test_snoozed_lists_what_comes_back_soonest_first(acme):
    conn = db.get_connection()
    later = db.add_work(conn, acme["id"], "me", "File taxes", remind_on=_in_days(30))
    sooner = db.add_work(conn, acme["id"], "me", "Renew the domain", remind_on=_in_days(2))

    assert _keys(db.now_queue(conn)["snoozed"]) == [f"r:{sooner}", f"r:{later}"]


def test_new_work_form_offers_a_day_for_me(client, acme):
    page = client.get(f"/projects/{acme['id']}/work").text

    assert 'name="remind_on"' in page


@pytest.mark.parametrize("route", ["project", "all"])
def test_new_work_for_me_on_a_day(client, acme, route):
    url, project = (f"/projects/{acme['id']}/items", None) if route == "project" else ("/projects/items", str(acme["id"]))
    data = {"kind": "me", "title": "Renew the domain", "remind_on": _in_days(5), **({"project": project} if project else {})}

    resp = client.post(url, data=data, follow_redirects=False)

    assert resp.status_code == 303 and "error=" not in resp.headers["location"]
    item = db.list_decision_requests(db.get_connection())[0]
    assert datetime.fromisoformat(item["snoozed_until"]).astimezone().date().isoformat() == _in_days(5)


def test_new_work_with_a_day_gone_by_says_why(client, acme):
    resp = client.post(f"/projects/{acme['id']}/items", data={"kind": "me", "title": "Renew", "remind_on": _in_days(-1)},
                       follow_redirects=False)

    assert "error=" in resp.headers["location"]
    assert db.list_decision_requests(db.get_connection()) == []


def test_snooze_until_a_day_from_now_and_work(client, acme):
    conn = db.get_connection()
    item_id = db.add_work(conn, acme["id"], "me", "Renew the domain")
    assert 'name="on"' in client.get("/").text
    assert 'name="on"' in client.get(f"/projects/{acme['id']}/work").text

    resp = client.post(f"/decisions/{item_id}/snooze", data={"preset": "date", "on": _in_days(4), "next": "/"},
                       follow_redirects=False)

    assert resp.status_code == 303 and resp.headers["location"] == "/"
    until = db.get_decision_request(db.get_connection(), item_id)["snoozed_until"]
    assert datetime.fromisoformat(until).astimezone().date().isoformat() == _in_days(4)
    assert "Snoozed (1)" in client.get("/").text


@pytest.mark.parametrize("day", ["", "yesterday"])
def test_snooze_without_a_usable_day_says_why(client, acme, day):
    conn = db.get_connection()
    item_id = db.add_work(conn, acme["id"], "me", "Renew the domain")
    day = _in_days(-1) if day == "yesterday" else day

    resp = client.post(f"/decisions/{item_id}/snooze", data={"preset": "date", "on": day, "next": "/"},
                       follow_redirects=False)

    assert resp.status_code == 303 and resp.headers["location"].startswith("/?error=")
    assert db.get_decision_request(db.get_connection(), item_id)["snoozed_until"] is None
