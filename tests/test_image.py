import json
import re

import pytest
from typer.testing import CliRunner

from conftest import FakeDocker
from depot import image as sandbox_image
from depot.cli import app


def build(cli: CliRunner, claude: str = "2.1.0", plugin: str = "1.0.0", *extra: str):
    return cli.invoke(
        app,
        [
            "image",
            "build",
            "--claude-code-version",
            claude,
            "--plugin-version",
            plugin,
            "--json",
            *extra,
        ],
    )


def tag_of(result) -> str:
    assert result.exit_code == 0, result.output
    return json.loads(result.output)["tag"]


def test_build_makes_an_image_and_names_its_tag(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """`depot image build --json` builds an image and reports its tag."""
    tag = tag_of(build(cli))

    assert fake_docker.tags() == [tag]


def test_the_tag_is_the_same_when_nothing_changes(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """Building twice with the same versions gives one tag and one image."""
    first = tag_of(build(cli))
    second = tag_of(build(cli))

    assert first == second
    assert fake_docker.tags() == [first]


def test_the_tag_changes_when_claude_code_changes(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """A new Claude Code version gives a new tag."""
    assert tag_of(build(cli, claude="2.1.0")) != tag_of(build(cli, claude="2.2.0"))


def test_the_tag_changes_when_the_plugin_changes(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """A new plugin version gives a new tag."""
    assert tag_of(build(cli, plugin="1.0.0")) != tag_of(build(cli, plugin="1.1.0"))


def test_every_docker_call_uses_depots_own_empty_docker_config(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """Docker runs with Depot's `DOCKER_CONFIG`, a folder holding an empty config."""
    build(cli)

    own = str(fake_docker.depot_state / "depot" / "docker")
    assert fake_docker.docker_configs() == {own}
    assert (
        json.loads((fake_docker.depot_state / "depot/docker/config.json").read_text())
        == {}
    )


def test_list_shows_versions_newest_first_as_json(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """`depot image list --json` gives each image's tag and versions, newest first."""
    old = tag_of(build(cli, claude="2.1.0", plugin="1.0.0"))
    new = tag_of(build(cli, claude="2.2.0", plugin="1.1.0"))

    result = cli.invoke(app, ["image", "list", "--json"])

    rows = json.loads(result.output)
    assert [
        (r["tag"], r["claude_code_version"], r["plugin_version"]) for r in rows
    ] == [
        (new, "2.2.0", "1.1.0"),
        (old, "2.1.0", "1.0.0"),
    ]


def test_list_prints_a_table_by_default(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """Without `--json`, `depot image list` prints the tag and both versions."""
    tag = tag_of(build(cli, claude="2.1.0", plugin="1.0.0"))

    result = cli.invoke(app, ["image", "list"])

    assert result.exit_code == 0
    assert tag in result.output
    assert "2.1.0" in result.output
    assert "1.0.0" in result.output


def test_images_beyond_the_newest_three_are_removed(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """Building a fourth image removes the oldest."""
    tags = [tag_of(build(cli, claude=f"2.{n}.0")) for n in range(4)]

    assert fake_docker.tags() == tags[1:] or set(fake_docker.tags()) == set(tags[1:])
    assert tags[0] not in fake_docker.tags()


def test_the_pinned_image_survives_pruning(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """An image named by `--pin` is kept even when it is beyond the newest three."""
    pinned = tag_of(build(cli, claude="2.0.0"))
    for n in range(1, 5):
        build(cli, f"2.{n}.0", "1.0.0", "--pin", pinned)

    assert pinned in fake_docker.tags()
    assert len(fake_docker.tags()) == 4


def test_a_build_whose_plugin_is_missing_from_the_init_line_fails(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """The smoke check fails the build, and the broken image is not kept."""
    fake_docker.script_init_line(plugins=[])

    result = build(cli)

    assert result.exit_code == 1
    assert fake_docker.tags() == []


def test_a_build_whose_init_line_shows_plugin_errors_fails(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """`plugin_errors` in the init line fails the smoke check."""
    fake_docker.script_init_line(plugin_errors=["boom"])

    result = build(cli)

    assert result.exit_code == 1
    assert fake_docker.tags() == []


def test_a_build_whose_image_lacks_the_drill_sergeant_guide_fails(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """The smoke check fails the build when the guide is not in the image."""
    fake_docker.script(guide_missing=True)

    result = build(cli)

    assert result.exit_code == 1
    assert fake_docker.tags() == []


def test_the_recipe_pins_drill_sergeant_to_a_commit_and_installs_its_guide() -> None:
    """The recipe installs drill-sergeant at a full commit SHA, then its guide."""
    recipe = (sandbox_image.RECIPE_DIR / "Dockerfile").read_text()

    assert re.search(r"ARG DRILL_SERGEANT_REF=[0-9a-f]{40}\b", recipe)
    assert "agent-guide --install" in recipe


def test_the_recipe_gates_the_guide_on_a_python_repo() -> None:
    """Claude is told to read the guide only in a repo that has a pyproject.toml."""
    recipe = (sandbox_image.RECIPE_DIR / "Dockerfile").read_text()
    gate = next(line for line in recipe.splitlines() if "If the repo has" in line)

    assert "pyproject.toml" in gate and "SKILL.md" in gate
    assert "/home/agent/.claude/CLAUDE.md" in recipe


def test_the_recipe_turns_off_the_builtin_code_review() -> None:
    """Only the Pocock code-review is reachable: the built-in one is turned off."""
    recipe = (sandbox_image.RECIPE_DIR / "Dockerfile").read_text()

    assert '["code-review"] = "off"' in recipe
    assert recipe.index("skillOverrides") > recipe.index("claude plugin install")


def test_the_recipe_runs_subagents_in_the_foreground() -> None:
    """Background tasks are off, so an agent waits for its reviews before reporting."""
    recipe = (sandbox_image.RECIPE_DIR / "Dockerfile").read_text()

    assert "ENV CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1" in recipe


def test_build_without_versions_resolves_the_newest(
    cli: CliRunner, fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no version options, Claude Code and the plugin resolve to the newest."""
    pages = {
        "https://registry.npmjs.org/@anthropic-ai/claude-code/latest": '{"version": "9.9.9"}',
        "https://raw.githubusercontent.com/mattpocock/skills/main/.claude-plugin/plugin.json": '{"version": "7.7.7"}',
    }
    monkeypatch.setattr(sandbox_image, "fetch_text", pages.__getitem__)

    result = cli.invoke(app, ["image", "build", "--json"])

    assert result.exit_code == 0, result.output
    row = json.loads(result.output)
    assert (row["claude_code_version"], row["plugin_version"]) == ("9.9.9", "7.7.7")


def test_the_pinned_tag_selects_that_image_else_the_newest(
    cli: CliRunner, fake_docker: FakeDocker
) -> None:
    """`image_pin` picks its tag; no pin picks the newest; a missing pin is refused."""
    old = tag_of(build(cli, claude="2.1.0"))
    new = tag_of(build(cli, claude="2.2.0"))
    images = sandbox_image.list_images()

    assert sandbox_image.select_image(images, old).tag == old
    assert sandbox_image.select_image(images, None).tag == new
    with pytest.raises(sandbox_image.ImageError):
        sandbox_image.select_image(images, "nope")
    with pytest.raises(sandbox_image.ImageError):
        sandbox_image.select_image([], None)


def test_build_says_so_when_docker_is_missing(
    cli: CliRunner, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no docker on PATH, build exits 1 rather than crashing."""
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))

    result = build(cli)

    assert result.exit_code == 1
