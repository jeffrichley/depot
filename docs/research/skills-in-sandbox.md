---
type: reference
---
# Research: how Pocock skills get into the sandbox

Ticket: [#2](https://github.com/jeffrichley/depot/issues/2) (map [#1](https://github.com/jeffrichley/depot/issues/1)). Blocks #6.
Date: 2026-12-03

Question: how does a waystation sandbox get `mattpocock/skills` (`/tdd`, `code-review`, `pr`) so a headless `claude -p` run actually invokes them? Bake into the image (copy `skills/` vs `claude plugin install`) or commit to the target repo's `.claude/skills/`; version pinning; print-mode behaviour; confirming from the transcript that a skill loaded.

## Recommendation

Bake the plugin into the image at build time, pinned to a tag, and have Depot's prompts call the fully-qualified names:

```dockerfile
# after the pinned Claude Code install, still USER agent
RUN claude plugin marketplace add mattpocock/skills#v1.3.2 \
 && claude plugin install mattpocock-skills@mattpocock \
 && claude plugin list | grep -q 'Version: 1.3.2'
```

Why this over the alternatives:

- **Out of the agent's reach.** Skills committed to the target repo's `.claude/skills/` sit in the clone the agent edits and show up in its diff. The Bar's premise is that anything the agent can edit it can game. Baked skills are read-only to the run in practice and never appear in the diff.
- **No per-repo footprint.** Depot works across many repos. Committing skills to each one means N copies to keep in sync and N diffs to review.
- **Pinned with the image**, like Claude Code (the waystation Dockerfile pins `CLAUDE_CODE_VERSION` and sets `DISABLE_AUTOUPDATER=1` for the same reason).
- **Plugin beats `COPY skills/`.** The upstream layout is `skills/<category>/<skill>/`, and Claude Code only discovers `<root>/<skill>/SKILL.md`. A verbatim copy of upstream `skills/` loads nothing (tested, below), so a copy needs flattening by hand. The plugin install handles layout and `plugin.json` for you.

Costs to accept:

- Plugin skills are namespaced: `/mattpocock-skills:tdd`, not `/tdd`. Depot prompts must use the qualified name.
- Claude Code ships bundled skills with bare names that collide with Pocock's: `code-review`, `debug`, `simplify`, `verify`. Bare `code-review` is the bundled one, not Pocock's. Pocock's `implement` / `implement-spec` call `Skill("tdd")` and `Skill("code-review")` unqualified, so Depot should not rely on them (and both are `disable-model-invocation: true`). Write Depot's own prompts that name `mattpocock-skills:tdd` etc.

## Findings

### 1. What waystation already guarantees

- The image, not the host, is where skills come from. ADR-0018: whatever an agent can use "comes from the image (user scope: `~/.claude` plugins, skills, settings, MCP servers, binaries) or the workspace's committed `.claude/` and `.mcp.json` (project scope); waystation injects no host paths per run and never mounts the host's `~/.claude`". (`docs/adr/0018-pure-agent-providers-bind-the-cli.md`)
- `ClaudeCode.command()` runs `claude -p --verbose --output-format stream-json --json-schema ... --permission-mode bypassPermissions`, prompt on stdin. It does **not** pass `--bare`, so skill and plugin discovery is on. (`src/waystation/agents/claude_code.py`)
- The example Dockerfile installs Claude Code as the `agent` user, pinned (`CLAUDE_CODE_VERSION=2.1.278`, `DISABLE_AUTOUPDATER=1`), then `COPY --chown=agent:agent skills/ /home/agent/.claude/skills/` and carries a commented template: `RUN claude plugin marketplace add ... && claude plugin install ...`. So both bake-in routes are already anticipated. (`examples/image/Dockerfile`)
- The sandbox env is cleared and allowlisted (ADR-0013). `HOME` must still resolve to `/home/agent` inside the exec, or user-scope skills and plugins won't be found. Worth one assertion in #6.
- The workspace is a clone of committed refs (ADR-0002), so only committed `.claude/` content reaches the run, never uncommitted local skills.

### 2. Print mode supports skills

Claude Code docs, [headless](https://code.claude.com/docs/en/headless):

- "User-invoked skills and custom commands work. Include `/skill-name` in the prompt string and Claude Code expands it before running." Built-in terminal-UI commands such as `/login` do not. Skills from MCP servers are unsupported.
- `--bare` skips skill, plugin and CLAUDE.md auto-discovery, and bare mode "doesn't get the list of available skills". Do not add `--bare` to `ClaudeCode(args=...)`. Docs say bare "will become the default for `-p` in a future release", so watch for it when bumping the pinned Claude Code.
- `claude -p` loads only the first skill when stacked (`/a /b`), the rest becomes arguments.
- Without `--bare`, a `-p` run does not show a workspace trust dialog.

[Skills docs](https://code.claude.com/docs/en/skills): personal `~/.claude/skills/<name>/SKILL.md`, project `.claude/skills/<name>/SKILL.md`, plugin skills load as `/plugin-name:skill-name` and "both load" alongside same-named local skills. Same-name precedence: enterprise over personal over project. Descriptions are always in context, full content loads on invocation.

### 3. Pinning

- Marketplace pin: `claude plugin marketplace add mattpocock/skills#v1.3.2`. `#ref` pins a branch or tag ([install docs](https://code.claude.com/docs/en/discover-plugins), [host docs](https://code.claude.com/docs/en/plugins/host-marketplace.md)). Upstream has tags `v1.0.0` ... `v1.3.2`; `v1.3.2` matches `plugin.json` `"version": "1.3.2"` (`.claude-plugin/plugin.json`).
- Version string: the manifest `version` wins over the commit SHA ([loading reference](https://code.claude.com/docs/en/plugins/loading.md#how-claude-code-computes-the-version)). A tag is movable, so also record the resolved SHA: `claude plugin install` writes `gitCommitSha` into `plugins/installed_plugins.json` (observed `d1478fc...` for `v1.3.2`).
- Auto-update: the README's own install line uses `@claude-plugins-official`, an official marketplace, which auto-updates by default. Installing from the `mattpocock` marketplace (non-official, auto-update off by default) plus the Dockerfile's existing `DISABLE_AUTOUPDATER=1` (which turns the whole pass off per the loading docs) gives a frozen image. A run is also short-lived and auto-update only fires in interactive sessions.
- `COPY` route pinning is whatever you vendored (a `git submodule` or a pinned download), and has no update story.

### 4. Experiments (Claude Code 2.1.335, no credentials, scratch config dir)

`claude plugin ...` and the `system/init` event both work without auth, so the install and the loading can be checked at build time.

| Setup | Result |
| --- | --- |
| `claude plugin marketplace add mattpocock/skills#v1.3.2` then `claude plugin install mattpocock-skills@mattpocock` | Installed, `Version: 1.3.2`, files under `plugins/cache/mattpocock/mattpocock-skills/1.3.2/` |
| `claude -p ... --output-format stream-json --verbose` init event | `plugins[]` lists `mattpocock-skills` (version 1.3.2); `skills[]` and `slash_commands[]` list `mattpocock-skills:tdd`, `:code-review`, `:pr`, ..., and also the bare bundled `code-review`, `debug`, `simplify`, `verify` |
| Flat copy of `tdd`, `code-review`, `pr` into `$CONFIG/skills/` | `tdd`, `pr`, `code-review` appear bare. `code-review` appeared once (collision with the bundled one resolved somehow; which body wins not checked) |
| Flat copy of `tdd` into project `.claude/skills/` | `tdd` appears bare |
| Verbatim `skills/` tree (category dirs) under project `.claude/skills/` | Nothing from it loads, only the bundled `code-review` |

Not exercised: an authenticated run (no credential here), so no skill body was actually expanded by the model.

### 5. Confirming from the transcript that a skill loaded

Three signals, strongest first:

1. **`system/init` event** (first line of stream-json). Docs: it "reports session metadata including the model, tools, MCP servers, and loaded plugins"; `plugins` lists loaded plugins and `plugin_errors` appears only on failure ([headless](https://code.claude.com/docs/en/headless)). Observed `skills` and `slash_commands` arrays too (above; the `skills` field is also in sandcastle's recorded fixture `src/__fixtures__/context-window/claude-code.stream.jsonl`, but is not in the docs page text I could read, so treat as observed, not documented). Assert `mattpocock-skills:tdd` in `skills` and no `plugin_errors`. Needs no credentials, so it can run as a Dockerfile `RUN` or a preflight exec.
2. **A `Skill` tool call.** When the model invokes a skill it emits an `assistant` `tool_use` named `Skill` with `input.skill` set to the name (`Skill` is in the init `tools` list, and sandcastle maps `Skill: "skill"` as the display arg field in `src/AgentProvider.ts`). waystation's `parse()` already turns this into `AgentToolUse(name="Skill", input={"skill": ...}, kind="other")`, so a Depot hook can count them per run. Prompt-triggered `/mattpocock-skills:tdd` may expand without a tool call (docs: "expands it before running"), so for assertion purposes prefer prompts that tell the agent to call the Skill tool, which is what Pocock's own `implement` skill does ("Call the Skill tool with ...").
3. **Behaviour.** The skill's own text steers output (tdd: red then green commits, tests first). Weak, but a useful sanity check in the review run.

Gap: waystation's `parse()` returns nothing for `system` events, and the agent exec keeps bounded output tails, so the init line is probably not visible to hooks. Signal 1 therefore belongs in the image build or a separate probe, not in the run's event stream, unless waystation gains a hook for it (file in waystation, do not fork).

### 6. How sandcastle does it

mattpocock/sandcastle does not install Pocock skills in its sandbox. Its `.sandcastle/Dockerfile` has no skills step, and `.sandcastle/implement-prompt.md` inlines the method ("use RGR: RED write one test, GREEN ...") instead of calling `/tdd`. Its own repo does keep committed project skills for developing sandcastle itself (its `CLAUDE.md` references a `verify` skill under `.agents/skills/`), which is the committed-in-repo route, used for maintainers, not for the agent runs it orchestrates. Depot therefore has no prior art to copy here.

## What #6 (live run) must verify

1. Build the image with the recommended lines at the pinned Claude Code (2.1.278). All experiments above ran on 2.1.335, so recheck the init fields and the `claude plugin` flags (`#ref` on `marketplace add`) on the pinned version, or bump the pin.
2. Inside the container as `agent`, with the sandbox's cleared env: `claude plugin list` shows `mattpocock-skills@mattpocock` `Version: 1.3.2`, and a `claude -p ... --output-format stream-json --verbose` init line shows `mattpocock-skills:tdd` in `skills` and no `plugin_errors`. Confirms `HOME` resolves correctly under the ADR-0013 allowlist.
3. With a real credential: a run whose prompt says to call the Skill tool with `mattpocock-skills:tdd` produces a `tool_use` named `Skill` with that `input.skill`, and its result is the skill body.
4. Check whether a prompt that starts with `/mattpocock-skills:tdd` fed on **stdin** (waystation's mode) expands. The docs say "in the prompt string", the experiment used argv.
5. Bare-name collision: decide `code-review` handling. Confirm that `mattpocock-skills:code-review` runs Pocock's two-axis review and not the bundled one, and that Depot never uses the bare name.
6. Frozen: no network skill fetch at run time. Run with the network blocked or with `DISABLE_AUTOUPDATER=1` set and confirm the installed version is unchanged after the run.
7. The run's diff contains no `.claude/skills` changes, and the target repo needs no skills committed.
