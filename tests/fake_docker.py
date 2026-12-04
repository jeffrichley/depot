"""A stand-in `docker` executable for the image tests (see the `fake_docker` fixture).

It speaks only the few commands Depot sends. State lives in `$FAKE_DOCKER_STATE`:
`images.json` (the images), `containers.json` (container id to run id), `calls.json` (the DOCKER_CONFIG each call saw) and an
optional `scenario.json` (`{"plugins": [...], "plugin_errors": [...]}` for the init line).
"""

import json
import os
import sys
from pathlib import Path

state = Path(os.environ["FAKE_DOCKER_STATE"])
args = sys.argv[1:]


def load(name: str, default):
    path = state / name
    return json.loads(path.read_text()) if path.exists() else default


def save(name: str, value) -> None:
    (state / name).write_text(json.dumps(value))


calls = load("calls.json", [])
calls.append({"args": args, "docker_config": os.environ.get("DOCKER_CONFIG")})
save("calls.json", calls)
config = os.environ.get("DOCKER_CONFIG")
if not config or not (Path(config) / "config.json").exists():
    sys.exit("fake docker: no usable DOCKER_CONFIG")

images: dict[str, dict] = load("images.json", {})

if args[0] == "build":
    ref = args[args.index("-t") + 1]
    build_args = dict(
        a.split("=", 1)
        for a in (args[i + 1] for i, x in enumerate(args) if x == "--build-arg")
    )
    if ref not in images:
        images[ref] = {
            "Id": f"sha256:{len(images) + 1:064x}",
            "Created": f"2026-01-01T00:{len(calls) // 60:02d}:{len(calls) % 60:02d}Z",
            "Config": {
                "Labels": {
                    "depot.claude-code-version": build_args.get(
                        "CLAUDE_CODE_VERSION", ""
                    ),
                    "depot.plugin-version": build_args.get("PLUGIN_VERSION", ""),
                }
            },
        }
        save("images.json", images)
elif args[0] == "tag":
    images[args[2]] = images[args[1]]
    save("images.json", images)
elif args[:2] == ["image", "ls"]:
    for ref in images:
        print(ref)
elif args[:2] == ["image", "inspect"]:
    for ref in args[args.index("--format") + 2 :]:
        if ref not in images:
            sys.exit(f"Error: No such image: {ref}")
        print(json.dumps({"RepoTags": [ref], **images[ref]}))
elif args[:2] == ["image", "rm"]:
    if args[2] in load("scenario.json", {}).get("busy", []):
        sys.exit(f"Error: image {args[2]} is being used by a running container")
    images.pop(args[2], None)
    save("images.json", images)
elif args[0] == "run":
    ref = args[args.index("--rm") + 1]
    command = args[args.index(ref) + 1 :]
    labels = images[ref]["Config"]["Labels"]
    scenario = load("scenario.json", {})
    if command[:2] == ["sh", "-c"] and "drill-sergeant" in command[2]:
        sys.exit(1 if scenario.get("guide_missing") else 0)
    if command[:2] == ["claude", "--version"]:
        print(f"{labels['depot.claude-code-version']} (Claude Code)")
    else:
        plugins = scenario.get("plugins", ["mattpocock-skills"])
        init = {
            "type": "system",
            "subtype": "init",
            "plugins": [{"name": name} for name in plugins],
        }
        if scenario.get("plugin_errors"):
            init["plugin_errors"] = scenario["plugin_errors"]
        print(json.dumps(init))
elif args[0] == "ps":
    wanted = args[args.index("--filter") + 1].split("=", 2)[2]
    for container, run_id in load("containers.json", {}).items():
        if run_id == wanted:
            print(container)
elif args[0] == "rm":
    held = load("containers.json", {})
    for container in args[3:]:
        held.pop(container, None)
        print(container)
    save("containers.json", held)
else:
    sys.exit(f"fake docker: unsupported {args}")
