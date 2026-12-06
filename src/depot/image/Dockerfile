# The depot-sandbox image: one for every repo and every role. Depot builds it locally on
# each host (`depot image build`); the tag is a hash of this file plus the build args.
#
# Waystation needs every one of these, whatever else changes:
#   - git, sh and coreutils (`sleep infinity`, `base64`)
#   - a writable /tmp
#   - a non-root user that owns /workspace; UID/GID are build args so a bind-mounted
#     workspace on Linux is the agent's own.
#
# Renovate bumps the base digest, uv, gh and just (see renovate.json).

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e

RUN apt-get update \
 && apt-get install -y --no-install-recommends git curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.12.9 /uv /uvx /usr/local/bin/

# renovate: datasource=github-releases depName=cli/cli
ARG GH_VERSION=2.106.1
# renovate: datasource=github-releases depName=casey/just
ARG JUST_VERSION=1.59.0
RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in amd64) just_arch=x86_64 ;; arm64) just_arch=aarch64 ;; *) exit 1 ;; esac; \
    curl -fsSL "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${arch}.tar.gz" \
      | tar -xz --strip-components=2 -C /usr/local/bin "gh_${GH_VERSION}_linux_${arch}/bin/gh"; \
    curl -fsSL "https://github.com/casey/just/releases/download/${JUST_VERSION}/just-${JUST_VERSION}-${just_arch}-unknown-linux-musl.tar.gz" \
      | tar -xz -C /usr/local/bin just; \
    gh --version; just --version

ARG UID=1000
ARG GID=1000
RUN groupadd --non-unique --gid "$GID" agent \
 && useradd --non-unique --uid "$UID" --gid "$GID" --create-home agent \
 && install -d -o agent -g agent /workspace

USER agent
WORKDIR /home/agent
ENV PATH="/home/agent/.local/bin:$PATH"

RUN uv python install 3.11 3.12 3.13 3.14

# Claude Code, autoupdater off, at the version resolved when the image is built.
ARG CLAUDE_CODE_VERSION
ENV DISABLE_AUTOUPDATER=1
# Subagents and shell commands run in the foreground. Headless, an agent that waits on a
# background review ends its turn, and `--json-schema` then forces its report before the
# review comes back, so findings were reported instead of fixed (quality-loop#64).
ENV CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1
RUN test -n "$CLAUDE_CODE_VERSION" \
 && curl -fsSL https://claude.ai/install.sh | bash -s "$CLAUDE_CODE_VERSION" \
 && claude --version

# The Pocock plugin, at the version resolved when the image is built.
ARG PLUGIN_VERSION
RUN test -n "$PLUGIN_VERSION" \
 && claude plugin marketplace add mattpocock/skills \
 && claude plugin install mattpocock-skills@mattpocock

# Only the Pocock code-review: the built-in skill of the same name is turned off, so a
# bare `code-review` (as `/implement` calls it) cannot reach the built-in one. Merged
# into the settings the plugin install wrote, which enable the plugin.
RUN uv run --no-project python -c 'import json, pathlib; \
p = pathlib.Path.home() / ".claude" / "settings.json"; \
d = json.loads(p.read_text()) if p.exists() else {}; \
d.setdefault("skillOverrides", {})["code-review"] = "off"; \
p.write_text(json.dumps(d, indent=2) + "\n")' \
 && grep -q '"code-review": "off"' /home/agent/.claude/settings.json

# pytest-drill-sergeant's agent guide, so the implementer writes tests to the rules the Bar
# checks. Pinned by hand to a full commit SHA (handbook infrastructure.md, "In-house tool
# pins"); Renovate does not move it. The guide lives outside any auto-loaded skill folder
# and ~/.claude/CLAUDE.md sends Claude to it only in a repo with a pyproject.toml, so a
# non-Python repo is untouched. `--install` writes into the current directory's repo, so
# it runs in a scratch one and the guide is moved out.
# drill-sergeant@c16f041 (main, 2026-12-04)
ARG DRILL_SERGEANT_REF=c16f0412e719f79f05f01dc6025ac3e2cd63e0eb
RUN set -eu; \
    uv tool install "git+https://github.com/jeffrichley/pytest-drill-sergeant@${DRILL_SERGEANT_REF}"; \
    scratch="$(mktemp -d)"; cd "$scratch"; touch CLAUDE.md; \
    drill-sergeant agent-guide --install; \
    mkdir -p /home/agent/.claude/drill-sergeant; \
    mv .claude/skills/drill-sergeant/SKILL.md /home/agent/.claude/drill-sergeant/SKILL.md; \
    printf '%s\n' \
      '## Tests: drill-sergeant (Python repos only)' \
      '' \
      'If the repo has a pyproject.toml, read /home/agent/.claude/drill-sergeant/SKILL.md before you write or change a test: the Bar checks tests with pytest-drill-sergeant. In any other repo, ignore this section.' \
      > /home/agent/.claude/CLAUDE.md; \
    cd /; rm -rf "$scratch"

LABEL depot.claude-code-version="$CLAUDE_CODE_VERSION" \
      depot.plugin-version="$PLUGIN_VERSION"
