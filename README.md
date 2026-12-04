# depot

Personal software factory: GitHub issues in, agent-built PRs out, a bar that auto-merges or routes to Jeff. Vocabulary: `GLOSSARY.md`.

```sh
just sync && just install-hooks
uv run depot --version
just check   # the gate
```

`depot check [--config FILE] [--json]` validates the host config (`--config`, `DEPOT_CONFIG`, else `~/.config/depot/config.toml`), each repo's `depot.toml`, App tokens and Gate config; exit 0/1/2. Credentials are env-only: `DEPOT_APP_ID` and `DEPOT_APP_PRIVATE_KEY` (PEM or base64) or `DEPOT_APP_PRIVATE_KEY_FILE`. `just contract` runs the Forge contract suite live against the proving-ground repo (outside the gate).

`depot status [--repo R] [--since 30d] [--json] [--exit-code]` shows the host (daemon, image, last poll, Limit wait, webhook), running Tickets, what waits on Jeff with its GitHub action, each Merge lane and per-Tier counts. It reads GitHub and Docker directly, so it works with the daemon down. Exit 0, 1 with `--exit-code` when something waits on Jeff, 2 on invalid config or options.

`depot export --since <ISO date> [--repo R]` prints per-PR history as JSON lines (one `kind` per record, each with a `schema_version`) for quality-loop: tier and deciding path, the Assessor's verdict enums, strikes, escalation outcome, plus Pause events, the Watch list and tier counts. `--since` is absolute (not `30d`); output is deterministic; exit 1 with no output when GitHub can't be read. Schema, nulls and the why-comment's `depot:decision` marker: `docs/export-schema.md`.

`depot watch` can be woken by signed GitHub webhooks (`webhook_port` in the host config, `DEPOT_WEBHOOK_SECRET` in the environment); `docs/webhooks.md` has the Tailscale Funnel and App settings.

`depot watch` runs the daemon; `depot upgrade` upgrades the package, rebuilds the sandbox image and restarts the daemon. Service definitions for systemd (WSL) and launchd (Mac), and the daily image refresh: `docs/running-as-a-service.md`.
