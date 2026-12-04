"""The `depot-sandbox` image: its tag, build, smoke check, listing and pruning.

One image serves every repo and every role. Each host builds its own; there is no
registry. The tag is a hash of the recipe (`image/Dockerfile`) and the build args, so it
moves when Claude Code or the plugin does and not otherwise. Every docker call runs with
Depot's own `DOCKER_CONFIG`, an empty config, so builds work headless.
"""

import hashlib
import json
import os
import subprocess
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

REPOSITORY = "depot-sandbox"
KEEP = 3
PLUGIN = "mattpocock-skills"
RECIPE_DIR = Path(__file__).with_name("image")

_CLAUDE_CODE_LATEST = "https://registry.npmjs.org/@anthropic-ai/claude-code/latest"
_PLUGIN_MANIFEST = "https://raw.githubusercontent.com/mattpocock/skills/main/.claude-plugin/plugin.json"
_GUIDE_PRESENT = (
    "test -s /home/agent/.claude/drill-sergeant/SKILL.md"
    " && grep -q drill-sergeant /home/agent/.claude/CLAUDE.md"
)
_STAGING = "building-"  # a new image lives under this tag until its smoke check passes
_LABEL_CLAUDE = "depot.claude-code-version"
_LABEL_PLUGIN = "depot.plugin-version"


class ImageError(Exception):
    """An image step failed; the message says which and why."""


@dataclass(frozen=True)
class Image:
    """One built `depot-sandbox` image."""

    tag: str
    image_id: str
    created: str
    claude_code_version: str
    plugin_version: str


def docker_config_dir() -> Path:
    """Depot's own docker config folder, under the XDG state home."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "depot" / "docker"


def prepare_docker_env() -> Path:
    """Point this process's docker calls at Depot's own empty `DOCKER_CONFIG`.

    Waystation's docker calls inherit the process environment, so this goes before any
    of them. An empty config also drops the docker context, so on a Mac where Docker
    Desktop's socket is not at `/var/run/docker.sock`, `DOCKER_HOST` is pointed at it.

    Returns:
        The config folder.
    """
    config = docker_config_dir()
    config.mkdir(parents=True, exist_ok=True)
    (config / "config.json").write_text("{}\n")
    os.environ["DOCKER_CONFIG"] = str(config)
    desktop = Path.home() / ".docker" / "run" / "docker.sock"
    no_default_socket = not Path("/var/run/docker.sock").exists()
    if "DOCKER_HOST" not in os.environ and no_default_socket and desktop.exists():
        os.environ["DOCKER_HOST"] = f"unix://{desktop}"
    return config


def _docker(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ImageError("docker not found on PATH") from exc


def _docker_ok(args: Sequence[str]) -> str:
    done = _docker(args)
    if done.returncode != 0:
        raise ImageError(f"docker {' '.join(args[:2])} failed: {done.stderr.strip()}")
    return done.stdout


def image_tag(recipe: bytes, build_args: Mapping[str, str]) -> str:
    """Hash the recipe and the build args into a tag.

    Args:
        recipe: The Dockerfile's bytes.
        build_args: Every build arg handed to the build.

    Returns:
        A 12-hex-digit tag, the same for the same inputs.
    """
    digest = hashlib.sha256(recipe)
    for key in sorted(build_args):
        digest.update(f"\n{key}={build_args[key]}".encode())
    return digest.hexdigest()[:12]


def fetch_text(url: str) -> str:
    """Fetch a URL's body; the one network call version resolution makes."""
    with urllib.request.urlopen(url, timeout=30) as response:
        return str(response.read().decode())


def latest_claude_code_version() -> str:
    """Resolve the newest Claude Code release."""
    return str(json.loads(fetch_text(_CLAUDE_CODE_LATEST))["version"])


def latest_plugin_version() -> str:
    """Resolve the newest version of the Pocock plugin."""
    return str(json.loads(fetch_text(_PLUGIN_MANIFEST))["version"])


def list_images() -> list[Image]:
    """List the `depot-sandbox` images, newest first."""
    refs = [
        line.strip()
        for line in _docker_ok(
            ["image", "ls", REPOSITORY, "--format", "{{.Repository}}:{{.Tag}}"]
        ).splitlines()
        if line.strip()
        and not line.endswith(":<none>")
        and not line.startswith(f"{REPOSITORY}:{_STAGING}")
    ]
    if not refs:
        return []
    out = _docker_ok(["image", "inspect", "--format", "{{json .}}", *refs])
    images = []
    for line in out.splitlines():
        info = json.loads(line)
        labels = info.get("Config", {}).get("Labels") or {}
        images.append(
            Image(
                tag=next(
                    ref.split(":", 1)[1]
                    for ref in info["RepoTags"]
                    if not ref.startswith(f"{REPOSITORY}:{_STAGING}")
                ),
                image_id=info["Id"],
                created=info["Created"],
                claude_code_version=labels.get(_LABEL_CLAUDE, ""),
                plugin_version=labels.get(_LABEL_PLUGIN, ""),
            )
        )
    return sorted(images, key=lambda image: image.created, reverse=True)


def select_image(images: Sequence[Image], pin: str | None) -> Image:
    """Choose the image runs use: the pinned tag, else the newest.

    Args:
        images: The images on this host, newest first.
        pin: The `image_pin` tag from the host config, or None.

    Returns:
        The chosen image.

    Raises:
        ImageError: Nothing built yet, or the pinned tag is not on this host.
    """
    if pin is not None:
        for image in images:
            if image.tag == pin:
                return image
        raise ImageError(
            f"pinned image {pin} is not on this host; see `depot image list`"
        )
    if not images:
        raise ImageError("no depot-sandbox image on this host; run `depot image build`")
    return images[0]


def prune(pin: str | None = None) -> list[str]:
    """Remove images beyond the newest three, never the pinned one.

    An image a running container still uses is left for the next prune, so a run that
    started on an old image finishes on it.

    Returns:
        The tags removed.
    """
    removed = []
    for image in list_images()[KEEP:]:
        if image.tag == pin:
            continue
        if _docker(["image", "rm", f"{REPOSITORY}:{image.tag}"]).returncode == 0:
            removed.append(image.tag)
    return removed


def smoke_check(ref: str, claude_code_version: str) -> str | None:
    """Run the image: `claude --version`, the drill-sergeant guide, then the init line.

    The init line must list the plugin.

    Args:
        ref: The image reference, `depot-sandbox:<tag>`.
        claude_code_version: The version `claude --version` must report.

    Returns:
        None when the image is sound, else why not.
    """
    version = _docker(["run", "--rm", ref, "claude", "--version"])
    if version.returncode != 0 or claude_code_version not in version.stdout:
        return f"`claude --version` did not report {claude_code_version}"
    guide = _docker(["run", "--rm", ref, "sh", "-c", _GUIDE_PRESENT])
    if guide.returncode != 0:
        return "the drill-sergeant agent guide is not in the image"
    init_run = _docker(
        [
            "run",
            "--rm",
            ref,
            "claude",
            "-p",
            "hi",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
    )
    for line in init_run.stdout.splitlines():
        try:
            init = json.loads(line)
        except json.JSONDecodeError:
            continue
        if init.get("type") == "system" and init.get("subtype") == "init":
            names = [plugin.get("name") for plugin in init.get("plugins", [])]
            if PLUGIN not in names:
                return f"init line does not list {PLUGIN}"
            if init.get("plugin_errors"):
                return f"init line shows plugin_errors: {init['plugin_errors']}"
            return None
    return "no init line from claude"


@dataclass(frozen=True)
class BuildResult:
    """What `build_image` did."""

    image: Image
    built: bool
    removed: list[str]


def build_image(
    claude_code_version: str | None = None,
    plugin_version: str | None = None,
    pin: str | None = None,
) -> BuildResult:
    """Build the image, smoke check it, and prune old ones.

    A tag already on this host is not rebuilt. A new image is built under a staging tag
    that runs never select, and takes its real tag only once its smoke check passes, so
    a broken image is never chosen and never counts among the kept ones.

    Args:
        claude_code_version: Claude Code to install; the newest when None.
        plugin_version: Plugin version to record; the newest when None.
        pin: The `image_pin` tag, kept through pruning.

    Returns:
        The image, whether it was built just now, and the tags pruned.

    Raises:
        ImageError: The build or the smoke check failed.
    """
    prepare_docker_env()
    claude = claude_code_version or latest_claude_code_version()
    plugin = plugin_version or latest_plugin_version()
    build_args = {
        "UID": str(os.getuid()),
        "GID": str(os.getgid()),
        "CLAUDE_CODE_VERSION": claude,
        "PLUGIN_VERSION": plugin,
    }
    tag = image_tag((RECIPE_DIR / "Dockerfile").read_bytes(), build_args)
    final = f"{REPOSITORY}:{tag}"
    staging = f"{REPOSITORY}:{_STAGING}{tag}"
    built = tag not in {image.tag for image in list_images()}
    if built:
        _docker(["image", "rm", staging])  # a leftover from a build that was cut off
        command = ["build", "-t", staging]
        for key, value in build_args.items():
            command += ["--build-arg", f"{key}={value}"]
        _docker_ok([*command, str(RECIPE_DIR)])
    problem = smoke_check(staging if built else final, claude)
    if built:
        if problem is None:
            _docker_ok(["tag", staging, final])
        _docker_ok(["image", "rm", staging])
    if problem is not None:
        raise ImageError(f"smoke check failed for {tag}: {problem}")
    removed = prune(pin)
    image = next(image for image in list_images() if image.tag == tag)
    return BuildResult(image=image, built=built, removed=removed)
