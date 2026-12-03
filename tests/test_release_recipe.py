"""A project says how it releases in .apo/release.toml: where its version lives, how
to test, how to tag, and where the release lands. Reading it is pure: nothing here
runs a command or touches the network; it only works out what a release would do."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

import apo
from apo import release

ROOT = Path(__file__).resolve().parents[1]

RECIPE = '''
test = "PYTHONPATH=src {repo}/.venv/bin/python -m pytest -q"

[version]
files = [
  { path = "pkg/__init__.py", pattern = '__version__ = "{version}"' },
  { path = "tests/test_version.py", pattern = 'Version: {version}' },
]

[ci]
workflow = "release.yml"

[[targets]]
kind = "pypi"
package = "getthing"

[[targets]]
kind = "local-install"
package = "getthing"
venv = "~/.local/share/thing-venv"
restart_dashboard = true
'''


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "thing"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / ".apo").mkdir()
    (root / ".apo" / "release.toml").write_text(RECIPE)
    (root / "pkg" / "__init__.py").write_text('"""Thing."""\n__version__ = "1.2.3"\n')
    (root / "tests" / "test_version.py").write_text('assert "Version: 1.2.3" in metadata\n')
    return root


def test_a_recipe_reads_with_sensible_defaults(repo):
    recipe = release.load_recipe(repo)

    assert recipe.branch == "main" and recipe.remote == "origin" and recipe.tag == "v{version}"
    assert [f.path for f in recipe.files] == ["pkg/__init__.py", "tests/test_version.py"]
    assert recipe.workflow == "release.yml"
    assert [t.kind for t in recipe.targets] == ["pypi", "local-install"]
    assert recipe.targets[1].restart_dashboard is True


def test_no_recipe_file_means_none(tmp_path):
    assert release.load_recipe(tmp_path) is None


def test_the_version_comes_from_the_files(repo):
    assert release.current_version(release.load_recipe(repo), repo) == "1.2.3"


def test_files_that_disagree_on_the_version_say_which(repo):
    (repo / "tests" / "test_version.py").write_text('assert "Version: 1.2.2" in metadata\n')

    with pytest.raises(release.RecipeError, match=r"tests/test_version.py.*1\.2\.2.*pkg/__init__.py.*1\.2\.3"):
        release.current_version(release.load_recipe(repo), repo)


def test_a_file_without_the_pattern_says_which(repo):
    (repo / "tests" / "test_version.py").write_text("nothing here\n")

    with pytest.raises(release.RecipeError, match="tests/test_version.py"):
        release.current_version(release.load_recipe(repo), repo)


@pytest.mark.parametrize("part, expected", [("patch", "1.2.4"), ("minor", "1.3.0"), ("major", "2.0.0")])
def test_the_next_version(part, expected):
    assert release.next_version("1.2.3", part) == expected


def test_a_version_that_isnt_x_y_z_is_refused():
    with pytest.raises(release.RecipeError):
        release.next_version("1.2", "patch")
    with pytest.raises(release.RecipeError):
        release.next_version("1.2.3", "huge")


def test_bumping_rewrites_only_the_version_in_every_file(repo):
    changed = release.bump_version(release.load_recipe(repo), repo, "1.2.4")

    assert changed == ["pkg/__init__.py", "tests/test_version.py"]
    assert (repo / "pkg" / "__init__.py").read_text() == '"""Thing."""\n__version__ = "1.2.4"\n'
    assert (repo / "tests" / "test_version.py").read_text() == 'assert "Version: 1.2.4" in metadata\n'


def test_bumping_writes_nothing_when_one_file_is_off(repo):
    (repo / "tests" / "test_version.py").write_text("nothing here\n")

    with pytest.raises(release.RecipeError):
        release.bump_version(release.load_recipe(repo), repo, "1.2.4")

    assert '"1.2.3"' in (repo / "pkg" / "__init__.py").read_text()


def test_a_pattern_with_braces_works(tmp_path):
    (tmp_path / ".apo").mkdir()
    (tmp_path / ".apo" / "release.toml").write_text(
        "[version]\nfiles = [{ path = \"package.json\", pattern = '\"version\": \"{version}\"' }]\n")
    (tmp_path / "package.json").write_text('{\n  "name": "thing",\n  "version": "0.9.1"\n}\n')
    recipe = release.load_recipe(tmp_path)

    assert release.current_version(recipe, tmp_path) == "0.9.1"
    release.bump_version(recipe, tmp_path, "0.10.0")
    assert '"version": "0.10.0"' in (tmp_path / "package.json").read_text()


@pytest.mark.parametrize("text, complaint", [
    ("[version]\nfiles = []\n", "files"),
    ("", "version"),
    ("[version]\nfiles = [{ path = 'a.py', pattern = 'no placeholder' }]\n", "{version}"),
    ("[version]\nfiles = [{ path = '../a.py', pattern = 'v={version}' }]\n", "inside the repo"),
    ("[version]\nfiles = [{ path = '/etc/a.py', pattern = 'v={version}' }]\n", "inside the repo"),
    ("tag = 'release'\n[version]\nfiles = [{ path = 'a.py', pattern = 'v={version}' }]\n", "tag"),
    ("tags = 'v{version}'\n[version]\nfiles = [{ path = 'a.py', pattern = 'v={version}' }]\n", "tags"),
    ("[version]\nfiles = [{ path = 'a.py', pattern = 'v={version}' }]\n[[targets]]\nkind = 'rubygems'\n", "rubygems"),
    ("[version]\nfiles = [{ path = 'a.py', pattern = 'v={version}' }]\n[[targets]]\nkind = 'pypi'\n", "package"),
    ("[version]\nfiles = [{ path = 'a.py', pattern = 'v={version}' }]\n[[targets]]\nkind = 'site'\nurl = 'ftp://x'\n", "http"),
    ("[version]\nfiles = [{ path = 'a.py', pattern = 'v={version}' }]\n[[targets]]\nkind = 'local-install'\npackage = 'x'\n", "venv"),
    ("[version\n", "TOML"),
])
def test_a_bad_recipe_says_what_is_wrong(text, complaint):
    with pytest.raises(release.RecipeError) as caught:
        release.parse_recipe(text)
    assert complaint in str(caught.value)


def test_each_published_target_has_a_check_that_the_version_landed():
    recipe = release.parse_recipe('''
[version]
files = [{ path = "a.py", pattern = "v={version}" }]
[[targets]]
kind = "pypi"
package = "getthing"
[[targets]]
kind = "npm"
package = "@acme/thing"
[[targets]]
kind = "site"
name = "Cloudflare Pages"
url = "https://thing.pages.dev/version.txt"
contains = "{version}"
''')

    checks = [release.target_check(t, "1.2.4") for t in recipe.targets]

    assert checks == [
        {"type": "http", "url": "https://pypi.org/pypi/getthing/1.2.4/json"},
        {"type": "http", "url": "https://registry.npmjs.org/@acme%2Fthing/1.2.4"},
        {"type": "http", "url": "https://thing.pages.dev/version.txt", "contains": "1.2.4"},
    ]


def test_a_local_install_installs_the_tag_into_its_venv(repo):
    target = release.load_recipe(repo).targets[1]

    assert release.target_check(target, "1.2.4") is None
    assert release.install_command(target, repo, "v1.2.4") == [
        str(Path.home() / ".local/share/thing-venv/bin/pip"), "install", f"git+file://{repo}@v1.2.4"]


def test_the_installed_version_is_read_from_the_venv(repo):
    target = release.load_recipe(repo).targets[1]
    venv = Path.home() / ".local/share/thing-venv"
    assert release.installed_version(target) is None

    info = venv / "lib" / "python3.12" / "site-packages" / "getthing-1.2.4.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Metadata-Version: 2.4\nName: getthing\nVersion: 1.2.4\n")

    assert release.installed_version(target) == "1.2.4"


def test_the_plan_says_what_a_release_would_do(repo):
    plan = release.plan(release.load_recipe(repo), repo, "minor")

    assert (plan["current"], plan["next"], plan["tag"]) == ("1.2.3", "1.3.0", "v1.3.0")
    assert plan["files"] == ["pkg/__init__.py", "tests/test_version.py"]
    assert plan["test"] == f"PYTHONPATH=src {repo}/.venv/bin/python -m pytest -q"
    assert plan["workflow"] == "release.yml"
    pypi, local = plan["targets"]
    assert pypi["label"] == "PyPI: getthing" and pypi["check"]["url"].endswith("/getthing/1.3.0/json")
    assert local["label"] == "Installed copy: ~/.local/share/thing-venv"
    assert local["install"][-1] == f"git+file://{repo}@v1.3.0" and local["restart_dashboard"] is True


def test_apos_own_recipe_matches_its_version():
    recipe = release.load_recipe(ROOT)

    assert release.current_version(recipe, ROOT) == apo.__version__
    assert [f.path for f in recipe.files] == [
        "src/apo/__init__.py", "tests/test_entry_points.py", "tests/test_wheel.py"]
    assert [(t.kind, t.package) for t in recipe.targets] == [("pypi", "getapo"), ("local-install", "getapo")]
    assert recipe.workflow == "release.yml"


def _cli(*args, cwd):
    return subprocess.run([sys.executable, "-m", "apo", "release", *args], capture_output=True, text=True,
                          cwd=cwd, env=dict(os.environ))


def test_release_check_shows_the_plan(repo, db_path):
    result = _cli("check", "--part", "minor", cwd=repo)

    assert result.returncode == 0, result.stderr
    assert "1.2.3 → 1.3.0" in result.stdout and "v1.3.0" in result.stdout
    assert "PyPI: getthing" in result.stdout and "Installed copy: ~/.local/share/thing-venv" in result.stdout


def test_release_check_without_a_recipe_says_where_it_looked(tmp_path, db_path):
    result = _cli("check", cwd=tmp_path)

    assert result.returncode == 1
    assert ".apo/release.toml" in result.stderr


def test_release_check_with_a_broken_recipe_says_why(repo, db_path):
    (repo / "tests" / "test_version.py").write_text("nothing here\n")

    result = _cli("check", cwd=repo)

    assert result.returncode == 1
    assert "tests/test_version.py" in result.stderr


def test_the_guides_example_recipe_parses():
    guide = (ROOT / "src" / "apo" / "resources" / "guide.md").read_text()
    section = guide[guide.index("## Releases"):guide.index("## For agents")]
    example = "\n".join(line[4:] for line in section.splitlines() if line.startswith("    ") or not line.strip())

    recipe = release.parse_recipe(example.strip() + "\n")

    assert [t.kind for t in recipe.targets] == ["npm", "site", "local-install"]


def test_an_npm_target_can_publish_from_here():
    recipe = release.parse_recipe('''
[version]
files = [{ path = "package.json", pattern = '"version": "{version}"' }]
[[targets]]
kind = "npm"
package = "@acme/thing"
publish = "local"
access = "public"
''')

    target = recipe.targets[0]
    assert (target.publish, target.access) == ("local", "public")
    assert release.publish_command(target) == ["npm", "publish", "--auth-type=web", "--access", "public"]
    assert release.target_check(target, "1.0.0")["url"].endswith("/@acme%2Fthing/1.0.0")


def test_an_npm_target_publishes_from_ci_unless_it_says_otherwise():
    recipe = release.parse_recipe('''
[version]
files = [{ path = "a.py", pattern = "v={version}" }]
[[targets]]
kind = "npm"
package = "thing"
''')

    assert recipe.targets[0].publish == "ci"


@pytest.mark.parametrize("line, complaint", [("publish = 'elsewhere'", "publish"), ("access = 'secret'", "access")])
def test_an_npm_target_with_a_bad_publish_or_access_says_so(line, complaint):
    with pytest.raises(release.RecipeError) as caught:
        release.parse_recipe(f'''
[version]
files = [{{ path = "a.py", pattern = "v={{version}}" }}]
[[targets]]
kind = "npm"
package = "thing"
{line}
''')
    assert complaint in str(caught.value)
