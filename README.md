# depot

Personal software factory: GitHub issues in, agent-built PRs out, a bar that auto-merges or routes to Jeff. Vocabulary: `GLOSSARY.md`.

```sh
just sync && just install-hooks
uv run depot --version
just check   # the gate
```

`depot check [--config FILE] [--json]` validates the host config (`--config`, `DEPOT_CONFIG`, else `~/.config/depot/config.toml`), each repo's `depot.toml`, App tokens (a warning when the App lacks the `workflows` permission) and Gate config; exit 0/1/2. Credentials are env-only: `DEPOT_APP_ID` and `DEPOT_APP_PRIVATE_KEY` (PEM or base64) or `DEPOT_APP_PRIVATE_KEY_FILE`. `just contract` runs the Forge contract suite live against the proving-ground repo (outside the gate).

`depot status [--repo R] [--since 30d] [--json] [--exit-code]` shows the host (daemon, image, last poll, Limit wait, webhook), running Tickets, what waits on Jeff with its GitHub action, each Merge lane and per-Tier counts. It reads GitHub and Docker directly, so it works with the daemon down. Exit 0, 1 with `--exit-code` when something waits on Jeff, 2 on invalid config or options.

`depot export --since <ISO date> [--repo R]` prints per-PR history as JSON lines (one `kind` per record, each with a `schema_version`) for quality-loop: tier and deciding path, the Assessor's verdict enums, strikes, escalation outcome, plus Pause events, the Watch list and tier counts. `--since` is absolute (not `30d`); output is deterministic; exit 1 with no output when GitHub can't be read. Schema, nulls and the why-comment's `depot:decision` marker: `docs/export-schema.md`.

Agents may change CI workflows, and the Assessor reviews the change before any workflow runs (`docs/ci-review.md`): the series is pushed to a branch with no PR, judged on the Playbook's CI integrity check, and only a cleared change gets its PR. A flagged one is deleted from GitHub and goes to Jeff with the reasons and the patch.

Onboarding a repo: observe first. Put `auto_merge = false` in its `depot.toml` and create its `ready-for-agent` label (Depot claims only issues with it). Observe mode holds the merge, not the Tier: each PR is labelled with the Bar's real tier (T0, T1 or T2), and a T0 or T1 also gets `depot:needs-jeff` with a why-comment saying it would have auto-merged but is held (no @mention). The Merge lane merges nothing in the repo. The Assessor judges every PR (a Protected path or suppression included), its verdict recorded. When you turn `auto_merge` on, PRs already held stay with you: remove `depot:needs-jeff` from one to release it into the lane on the next poll. `depot status` shows `agreed X of Y` per repo over its last 30 Depot PRs (the Assessor's T1 merged unchanged by Jeff, or its T2 that Jeff changed or closed); at about 10 agreements, set `auto_merge = true`. The code default stays `true`; `depot check` warns on a repo with it on and fewer than 10 agreements, and on one with no `ready-for-agent` label.

`depot watch` can be woken by signed GitHub webhooks (`webhook_port` in the host config, `DEPOT_WEBHOOK_SECRET` in the environment); `docs/webhooks.md` has the Tailscale Funnel and App settings.

Run transcripts: every agent run's raw stream-json lines (Ticket, Resolver and Assessor runs, pre-PR CI reviews) are appended as they stream to `$XDG_STATE_HOME/depot/clones/.transcripts/<owner>/<repo>/<run_id>.jsonl` (default `~/.local/state/depot/clones/...`; an Assessor run's is `<run_id>.assessor.jsonl`), so a killed run keeps its partial record. The PR's `## Run` section and escalation comments name the path. `depot watch` deletes transcripts older than 30 days at start; a failed prune shows in `depot status` errors. Details: `docs/running-as-a-service.md`.

`depot watch` runs the daemon; `depot upgrade` upgrades the package, rebuilds the sandbox image and restarts the daemon. Service definitions for systemd (WSL) and launchd (Mac), and the daily image refresh: `docs/running-as-a-service.md`.
