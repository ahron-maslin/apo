"""How a project releases, as its .apo/release.toml says.

Reading a recipe runs nothing and reaches no network: it works out what a release
would do (the next version, the files to bump, the tag, where it lands and how to
tell it landed) so that can be shown before anyone presses Release. The recipe is a
file in the repo, so every change to it goes through the same review as the code.
Each published target is checked through apo's verify module, which has no "run this
command" check.
"""
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import quote

from apo import config

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

RECIPE_PATH = ".apo/release.toml"
PARTS = ("patch", "minor", "major")
TARGET_KINDS = ("pypi", "npm", "site", "local-install")
_VERSION = r"\d+\.\d+\.\d+"
_TOP_KEYS = ("branch", "remote", "tag", "test", "version", "ci", "targets")
_TARGET_KEYS = {
    "pypi": ("package",),
    "npm": ("package", "publish", "access"),
    "site": ("url", "contains", "name"),
    "local-install": ("package", "venv", "restart_dashboard"),
}
_REQUIRED = {"pypi": ("package",), "npm": ("package",), "site": ("url",), "local-install": ("package", "venv")}


class RecipeError(ValueError):
    pass


@dataclass(frozen=True)
class VersionFile:
    path: str
    pattern: str


@dataclass(frozen=True)
class Target:
    kind: str
    package: str | None = None
    url: str | None = None
    contains: str | None = None
    name: str | None = None
    venv: str | None = None
    restart_dashboard: bool = False
    publish: str = "ci"
    access: str | None = None


@dataclass(frozen=True)
class Recipe:
    files: tuple[VersionFile, ...]
    targets: tuple[Target, ...] = ()
    branch: str = "main"
    remote: str = "origin"
    tag: str = "v{version}"
    test: str | None = None
    workflow: str | None = None


def load_recipe(repo_path) -> Recipe | None:
    path = Path(repo_path) / RECIPE_PATH
    if not path.is_file():
        return None
    return parse_recipe(path.read_text(encoding="utf-8"))


def _no_unknown_keys(table: dict, allowed, where: str) -> None:
    extra = sorted(set(table) - set(allowed))
    if extra:
        raise RecipeError(f"{where}: unknown {'keys' if len(extra) > 1 else 'key'} {', '.join(extra)} "
                          f"(it takes {', '.join(sorted(allowed))}).")


def _string(table: dict, key: str, where: str, required: bool = False) -> str | None:
    value = table.get(key)
    if value is None:
        if required:
            raise RecipeError(f"{where} needs {key}.")
        return None
    if not isinstance(value, str) or not value.strip():
        raise RecipeError(f"{where}: {key} should be a non-empty string.")
    return value


def _table(value, where: str) -> dict:
    if not isinstance(value, dict):
        raise RecipeError(f"{where} should be a table.")
    return value


def _version_file(entry, index: int) -> VersionFile:
    where = f"[version] files[{index}]"
    entry = _table(entry, where)
    _no_unknown_keys(entry, ("path", "pattern"), where)
    path = _string(entry, "path", where, required=True)
    pattern = _string(entry, "pattern", where, required=True)
    if pattern.count("{version}") != 1:
        raise RecipeError(f"{where}: pattern {pattern!r} should contain {{version}} once, where the version goes.")
    posix = PurePosixPath(path)
    if posix.is_absolute() or PureWindowsPath(path).drive or ".." in posix.parts or path.startswith("~"):
        raise RecipeError(f"{where}: {path!r} should be a path inside the repo, relative to its root.")
    return VersionFile(path=path, pattern=pattern)


def _target(entry, index: int) -> Target:
    where = f"targets[{index}]"
    entry = _table(entry, where)
    kind = entry.get("kind")
    if kind not in TARGET_KINDS:
        raise RecipeError(f"{where}: unknown kind {kind!r} (one of {', '.join(TARGET_KINDS)}).")
    _no_unknown_keys(entry, ("kind", *_TARGET_KEYS[kind]), f"{where} ({kind})")
    fields = {key: _string(entry, key, f"{where} ({kind})", required=key in _REQUIRED[kind])
              for key in _TARGET_KEYS[kind] if key != "restart_dashboard"}
    if kind == "site" and not fields["url"].startswith(("http://", "https://")):
        raise RecipeError(f"{where} (site): url should be an http(s) address.")
    restart = entry.get("restart_dashboard", False)
    if not isinstance(restart, bool):
        raise RecipeError(f"{where} ({kind}): restart_dashboard should be true or false.")
    if fields.get("publish") not in (None, "ci", "local"):
        raise RecipeError(f"{where} (npm): publish should be \"ci\" (the workflow publishes it, the default) "
                          f"or \"local\" (the release runs npm publish here).")
    if fields.get("access") not in (None, "public", "restricted"):
        raise RecipeError(f"{where} (npm): access should be \"public\" or \"restricted\".")
    fields["publish"] = fields.get("publish") or "ci"
    return Target(kind=kind, restart_dashboard=restart, **fields)


def parse_recipe(text: str) -> Recipe:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RecipeError(f"{RECIPE_PATH} isn't valid TOML: {exc}") from None
    _no_unknown_keys(data, _TOP_KEYS, RECIPE_PATH)
    if "version" not in data:
        raise RecipeError("Say where the version lives: a [version] table with files = [{ path, pattern }].")
    version = _table(data["version"], "[version]")
    _no_unknown_keys(version, ("files",), "[version]")
    files = version.get("files")
    if not isinstance(files, list) or not files:
        raise RecipeError("[version] files is empty: list at least the file the version is read from.")
    tag = _string(data, "tag", RECIPE_PATH) or "v{version}"
    if "{version}" not in tag:
        raise RecipeError(f"tag {tag!r} should contain {{version}}, as in v{{version}}.")
    ci = _table(data.get("ci", {}), "[ci]")
    _no_unknown_keys(ci, ("workflow",), "[ci]")
    targets = data.get("targets", [])
    if not isinstance(targets, list):
        raise RecipeError("targets should be a list of [[targets]] tables.")
    return Recipe(
        files=tuple(_version_file(entry, i) for i, entry in enumerate(files)),
        targets=tuple(_target(entry, i) for i, entry in enumerate(targets)),
        branch=_string(data, "branch", RECIPE_PATH) or "main",
        remote=_string(data, "remote", RECIPE_PATH) or "origin",
        tag=tag,
        test=_string(data, "test", RECIPE_PATH),
        workflow=_string(ci, "workflow", "[ci]"),
    )


def _pattern_re(pattern: str) -> re.Pattern:
    before, after = pattern.split("{version}")
    return re.compile(re.escape(before) + f"(?P<version>{_VERSION})" + re.escape(after))


def _read(repo_path, version_file: VersionFile) -> str:
    try:
        return (Path(repo_path) / version_file.path).read_text(encoding="utf-8")
    except OSError:
        raise RecipeError(f"{version_file.path} doesn't exist (the recipe reads the version from it).") from None


def current_version(recipe: Recipe, repo_path) -> str:
    """The version every listed file agrees on."""
    found = []
    for version_file in recipe.files:
        versions = {m.group("version") for m in _pattern_re(version_file.pattern).finditer(_read(repo_path, version_file))}
        if not versions:
            raise RecipeError(f"{version_file.path} doesn't contain {version_file.pattern!r} with a version in it.")
        if len(versions) > 1:
            raise RecipeError(f"{version_file.path} has more than one version: {', '.join(sorted(versions))}.")
        found.append((version_file.path, versions.pop()))
    first_path, version = found[0]
    for path, other in found[1:]:
        if other != version:
            raise RecipeError(f"{path} says {other} but {first_path} says {version}; they should agree before a release.")
    return version


def next_version(version: str, part: str) -> str:
    if part not in PARTS:
        raise RecipeError(f"Bump {', '.join(PARTS[:-1])} or {PARTS[-1]}, not {part!r}.")
    if not re.fullmatch(_VERSION, version):
        raise RecipeError(f"{version!r} isn't a version like 1.2.3.")
    major, minor, patch = (int(n) for n in version.split("."))
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def bump_version(recipe: Recipe, repo_path, new_version: str) -> list[str]:
    """Write new_version into every listed file. Checks them all first, so a file that
    is off leaves every file as it was."""
    if not re.fullmatch(_VERSION, new_version):
        raise RecipeError(f"{new_version!r} isn't a version like 1.2.3.")
    current = current_version(recipe, repo_path)
    rewritten = []
    for version_file in recipe.files:
        old = version_file.pattern.replace("{version}", current)
        new = version_file.pattern.replace("{version}", new_version)
        rewritten.append((version_file, _read(repo_path, version_file).replace(old, new)))
    for version_file, text in rewritten:
        (Path(repo_path) / version_file.path).write_text(text, encoding="utf-8")
    return [version_file.path for version_file, _ in rewritten]


def tag_for(recipe: Recipe, version: str) -> str:
    return recipe.tag.replace("{version}", version)


def tests_to_run(recipe: Recipe, repo_path) -> str | None:
    """{repo} is the project's own folder, so a release worked in a scratch worktree
    can still use the virtualenv that lives there."""
    return recipe.test.replace("{repo}", shlex.quote(str(Path(repo_path).absolute()))) if recipe.test else None


def target_check(target: Target, version: str) -> dict | None:
    """A verify-module check that version has landed, for targets published elsewhere."""
    if target.kind == "pypi":
        return {"type": "http", "url": f"https://pypi.org/pypi/{target.package}/{version}/json"}
    if target.kind == "npm":
        return {"type": "http", "url": f"https://registry.npmjs.org/{quote(target.package, safe='@')}/{version}"}
    if target.kind == "site":
        check = {"type": "http", "url": target.url.replace("{version}", version)}
        if target.contains:
            check["contains"] = target.contains.replace("{version}", version)
        return check
    return None


def publishes_here(target: Target) -> bool:
    return target.kind == "npm" and target.publish == "local"


def npm_bin() -> str:
    return config.setting("NPM_BIN") or "npm"


def publish_command(target: Target) -> list[str]:
    """npm publish with the browser sign-in: an account with a security key gets a link
    to confirm in, and npm waits for it."""
    return [npm_bin(), "publish", "--auth-type=web", *(["--access", target.access] if target.access else [])]


def npm_whoami_command() -> list[str]:
    return [npm_bin(), "whoami"]


def npm_login_command() -> list[str]:
    """npm's browser sign-in: it prints a link to confirm in (with a security key, if the
    account has one) and waits for it."""
    return [npm_bin(), "login", "--auth-type=web"]


def install_dependencies_command(checkout) -> list[str]:
    """What a fresh checkout needs before npm publish can build it."""
    return [npm_bin(), "ci" if (Path(checkout) / "package-lock.json").is_file() else "install"]


def _venv(target: Target) -> Path:
    return Path(target.venv).expanduser()


def install_command(target: Target, repo_path, tag: str) -> list[str]:
    """Install the tagged release from the repo into the target's virtualenv. Not
    --no-deps: a release that adds a dependency must bring it along."""
    venv = _venv(target)
    pip = venv / "bin" / "pip"
    if not pip.exists() and (venv / "Scripts" / "pip.exe").exists():
        pip = venv / "Scripts" / "pip.exe"
    return [str(pip), "install", f"git+{Path(repo_path).absolute().as_uri()}@{tag}"]


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name).lower()


def _version_key(version: str) -> tuple:
    return tuple(int(n) if n.isdigit() else 0 for n in version.split("."))


def installed_version(target: Target) -> str | None:
    """The package's version in the target's virtualenv, read from its dist-info."""
    venv = _venv(target)
    found = []
    for info in [*venv.glob("lib/python*/site-packages/*.dist-info"), *venv.glob("Lib/site-packages/*.dist-info")]:
        if _normalized(info.name[: -len(".dist-info")].rsplit("-", 1)[0]) != _normalized(target.package):
            continue
        try:
            metadata = (info / "METADATA").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        version = next((line.split(":", 1)[1].strip() for line in metadata.splitlines()
                        if line.startswith("Version:")), None)
        if version:
            found.append(version)
    return max(found, key=_version_key) if found else None


def _home_short(path: str) -> str:
    expanded, home = str(Path(path).expanduser()), str(Path.home())
    return "~" + expanded[len(home):] if expanded == home or expanded.startswith(home + "/") else expanded


def target_label(target: Target) -> str:
    if target.kind == "pypi":
        return f"PyPI: {target.package}"
    if target.kind == "npm":
        return f"npm: {target.package}"
    if target.kind == "site":
        return f"{target.name}: {target.url}" if target.name else target.url
    return f"Installed copy: {_home_short(target.venv)}"


def plan(recipe: Recipe, repo_path, part: str = "patch") -> dict:
    """What releasing would do now, without doing any of it."""
    current = current_version(recipe, repo_path)
    new = next_version(current, part)
    tag = tag_for(recipe, new)
    targets = []
    for target in recipe.targets:
        entry = {"kind": target.kind, "label": target_label(target)}
        check = target_check(target, new)
        if check:
            entry["check"] = check
        if target.kind == "local-install":
            entry["install"] = install_command(target, repo_path, tag)
            entry["restart_dashboard"] = target.restart_dashboard
        if publishes_here(target):
            entry["publish_here"] = publish_command(target)
        targets.append(entry)
    return {
        "current": current, "next": new, "part": part, "tag": tag,
        "branch": recipe.branch, "remote": recipe.remote,
        "files": [f.path for f in recipe.files],
        "test": tests_to_run(recipe, repo_path),
        "workflow": recipe.workflow,
        "targets": targets,
    }


def describe(release_plan: dict) -> str:
    p = release_plan
    lines = [
        f"Release {p['current']} → {p['next']} ({p['part']}), tagged {p['tag']}",
        f"  Bumps: {', '.join(p['files'])}",
        f"  Tests: {p['test']}" if p["test"] else '  Tests: none (add test = "..." to run them before tagging)',
        f"  Pushes {p['branch']} and the tag to {p['remote']}"
        + (f"; CI: {p['workflow']}" if p["workflow"] else ""),
    ]
    if not p["targets"]:
        lines.append("  Lands on: nothing yet; the release only tags and pushes")
    else:
        for target in p["targets"]:
            if "publish_here" in target:
                lines.append(f"  Publishes here: {' '.join(target['publish_here'])} (npm asks for your security key)")
        lines.append("  Lands on:")
        for target in p["targets"]:
            if "check" in target:
                lines.append(f"    {target['label']} (checks {target['check']['url']})")
            else:
                restart = ", then restarts the dashboard" if target.get("restart_dashboard") else ""
                lines.append(f"    {target['label']} (installs {p['tag']}{restart})")
    return "\n".join(lines)
