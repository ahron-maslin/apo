"""Where an item's work is between done and live: Done → Merged → Released → Live.

From what apo recorded (the merge of the item's branch, the releases that shipped it)
and, for work from before it recorded them, from git: the branch itself, and the
release tags that contain its commit. Released shows only where the folder has a
release recipe, and Live only where a release can check that it landed."""
import subprocess

from apo import db, release, release_runner

CHECKS = ("verify", "install")
_UNSET = object()


def item_trail(conn, item: dict, merge=_UNSET) -> dict | None:
    """{"stops": [...]}, each stop {key, state, label, detail, at, href, ...}; state is
    done, next, running, failed or pending. None for an item whose work was never on a
    branch apo can see."""
    if item.get("status") != "resolved":
        return None
    record = db.item_merge_record(conn, item["id"])
    releases = db.item_releases(conn, item["id"])
    if merge is _UNSET:
        merge = db.item_merge(conn, item)
    if not (record or merge or releases):
        return None
    repository_id = ((record or {}).get("repository_id") or (merge or {}).get("repository_id")
                     or (releases[0]["repository_id"] if releases else None) or item.get("repository_id"))
    repository = db.get_repository(conn, repository_id) if repository_id else None
    path = repository["local_path"] if repository else None
    recipe = _recipe(path)
    merged = bool(record) or bool(merge and merge["merged"]) or bool(releases)
    stops = [_done(conn, item), _merged(record, merge, merged)]
    if recipe is None and not releases:
        return {"stops": stops}
    shipped = _shipped_by(conn, releases, record, merge, merged, path, repository_id, recipe)
    stops.append(_released(conn, item, shipped, merged, path, repository_id))
    live = _live(shipped, recipe)
    if live:
        stops.append(live)
    return {"stops": stops}


def _recipe(path: str | None):
    if not path:
        return None
    try:
        return release.load_recipe(path)
    except release.RecipeError:
        return None


def _done(conn, item: dict) -> dict:
    session = db.dispatched_session(conn, item)
    return {"key": "done", "state": "done", "label": "Done", "at": item.get("resolved_at"),
            "detail": "by an agent" if session else None,
            "href": f"/sessions/{session['id']}" if session else None}


def _merged(record: dict | None, merge: dict | None, merged: bool) -> dict:
    into = (record or {}).get("into_branch") or (merge or {}).get("default_branch") or "main"
    branch = (record or {}).get("branch") or (merge or {}).get("branch")
    what = f"`{branch}` into `{into}`" if branch else f"into `{into}`"
    if record:
        return {"key": "merged", "state": "done", "label": f"Merged {what}",
                "detail": (record["commit_sha"] or "")[:7] or None, "at": record["merged_at"]}
    if merged:
        return {"key": "merged", "state": "done", "label": f"Merged {what}",
                "detail": ((merge or {}).get("commit") or "")[:7] or None}
    return {"key": "merged", "state": "next", "label": f"Merge {what}"}


def _shipped_by(conn, releases, record, merge, merged, path, repository_id, recipe) -> dict | None:
    """The release that carried the item: the newest apo recorded it in, else the first
    release tag that contains its commit."""
    if releases:
        return {"release": releases[0], "tag": releases[0]["tag"]}
    sha = (record or {}).get("commit_sha") or (merge or {}).get("commit")
    if not (sha and merged and path and recipe):
        return None
    try:
        out = subprocess.run(["git", "-C", path, "tag", "--contains", sha, "--list", recipe.tag.replace("{version}", "*"),
                              "--sort=creatordate"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    tags = out.stdout.split() if out.returncode == 0 else []
    if not tags:
        return None
    return {"release": db.release_by_tag(conn, repository_id, tags[0]), "tag": tags[0]}


def _released(conn, item, shipped, merged, path, repository_id) -> dict:
    release_page = f"/projects/{item['project_id']}/release?folder={repository_id}"
    if shipped:
        rel = shipped["release"]
        if rel is None:
            return {"key": "released", "state": "done", "label": f"Released in {shipped['tag']}"}
        href = f"/releases/{rel['id']}"
        if rel["status"] == "done":
            return {"key": "released", "state": "done", "label": f"Released in {rel['version']}", "href": href,
                    "at": rel["finished_at"]}
        if rel["status"] == "running":
            return {"key": "released", "state": "running", "label": f"Releasing {rel['version']}", "href": href}
        pushed = any(s["key"] == "push" and s["status"] == "done" for s in rel["steps"])
        return {"key": "released", "state": "failed", "href": href, "at": rel["finished_at"],
                "label": f"Release {rel['version']} " + ("failed" if rel["status"] == "failed" else "was cut off"),
                "retry_id": rel["id"] if pushed else None,
                **({} if pushed else {"release_href": release_page, "release_label": "Release again"})}
    if not merged:
        return {"key": "released", "state": "pending", "label": "Released"}
    others = [i for i in release_runner.unreleased_items(conn, item["project_id"], path) if i["id"] != item["id"]]
    return {"key": "released", "state": "next", "label": "Not released yet",
            "detail": f"{len(others)} other item{'s' if len(others) != 1 else ''} waiting" if others else "Nothing else waiting",
            "release_href": release_page, "release_label": "Release…"}


def _live(shipped: dict | None, recipe) -> dict | None:
    """Only where a release checks that it landed: a version on npm or PyPI, or installed."""
    rel = (shipped or {}).get("release")
    if rel:
        checks = [s for s in rel["steps"] if s["key"] in CHECKS]
        if not checks:
            return None
        live = rel["status"] == "done" and all(s["status"] in ("done", "skipped") for s in checks)
        return {"key": "live", "state": "done" if live else "pending", "label": "Live",
                "detail": "; ".join(s["detail"] for s in checks if s.get("detail")) or None,
                "href": f"/releases/{rel['id']}" if live else None}
    if recipe and any(s["key"] in CHECKS for s in release_runner._steps(recipe, [])):
        return {"key": "live", "state": "pending", "label": "Live"}
    return None
