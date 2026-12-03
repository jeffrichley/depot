# How hard can Depot drive a Claude Max subscription?

Resolves jeffrichley/depot#5. Researched 2026-12-03. Limits and policy change without notice; every claim carries its source and date. Items marked **UNVERIFIED** were not confirmed from a primary source.

## Short answer

- **Sustainable concurrency:** Anthropic publishes no token counts and no concurrency cap for Max. All usage (claude.ai and Claude Code, all runs on the account) draws on one shared pool: a 5-hour session limit plus a weekly limit. The binding constraint is total token burn, not the number of parallel runs. Recommendation (judgment, not a documented number): start `fan_out(max_concurrency=2)`, raise to 3-4 only after measuring session and weekly burn on real Depot runs. Parallelism shortens wall-clock time; it does not raise the ceiling.
- **Terms:** Gray, leaning permitted for Jeff's own repos, run by Jeff, on his own token. `claude setup-token` is documented by Anthropic for "CI pipelines and scripts". The Consumer Terms ban bot/script access to the Services except via API key or "where we otherwise explicitly permit it", and Anthropic says advertised limits "assume ordinary, individual usage". No document defines "ordinary" or caps unattended or parallel use. Enforcement is allowed "without prior notice". Keep an API-key fallback.
- **Limit hit:** Claude Code prints a message such as `You've hit your session limit · resets 3:45pm` and blocks further requests until reset. In `-p` mode the failure appears as the result on stdout with a non-zero exit. Waystation has no limit-specific failure: it surfaces this as `RunFailed` with an `AgentExited(exit_code, stdout_tail, stderr_tail)` failure. Depot must string-match the tail to tell "limit hit" from other crashes.

## 1. What limits apply

From Anthropic Help Center and Claude Code docs, fetched 2026-12-03.

- Limits are shared across Claude and Claude Code: "all activity in both tools counts against the same limits." Source: Help Center, "Use Claude Code with your Pro, Max, or Ultra plan", dated 2026-10-30.
- Pro and Max have a five-hour session limit and a weekly limit. Max also has a separate weekly limit for Fable. Same source. "What is the Max plan?" (2026-10-30) says Max gives "five times the Pro plan's usage every five hours and every week" (the 5x tier) and describes a weekly limit across all models plus a separate Fable weekly limit.
- The weekly limit resets at a fixed per-account time. Source: Help Center, "How do usage and length limits work?" (marked "Updated over a month ago" at fetch).
- Usage depends on conversation length, complexity, features, model and effort level. Same source.
- Usage counts against the session and weekly allowances at the same time: "A single burst of heavy activity, such as a large workflow fanout, can exhaust the weekly allowance before the session window resets." Source: Claude Code docs, Errors, "You've hit your session limit" (code.claude.com/docs/en/errors, 2026-12-03). This is the direct warning for `fan_out`.
- Anthropic may change limits: "We may adjust usage limits at our discretion to manage capacity and ensure fair access to all users... We don't guarantee uninterrupted service." Source: "How do usage and length limits work?"
- No prompt or token counts appear on the current pages. A search snippet from older help pages quoted message estimates (for example "at least 225 messages every five hours" for 5x); those did not appear in the pages fetched, so treat any such number as stale. **UNVERIFIED** for current values.
- No page states a cap on parallel sessions or concurrent requests for subscription auth. The only concurrency advice is under the `429` entry: "Reduce concurrency: avoid running many parallel subagents, or switch to a smaller model... for high-volume scripted runs" (Errors page, 2026-12-03).
- Model scope: the session and weekly limits are shared across all models; Opus and Sonnet limits apply per family (Errors page). Using a smaller model for implementation runs likely stretches the pool (inference; Anthropic does not publish relative cost).
- Overflow: usage credits let a paid plan continue past limits at standard API rates (Help Center, "Manage usage credits for paid Claude plans", updated about 3 weeks before 2026-12-03). Monthly API credits included with Max "can't be used in Claude Code" (Help Center, 2026-10-30). Credits are opt-in, so a Depot run never silently becomes metered spend unless Jeff enables them.

## 2. `setup-token`

Source: Claude Code docs, Authentication (2026-12-03).

- `claude setup-token` prints a one-year OAuth token, saves it nowhere, and is used as `CLAUDE_CODE_OAUTH_TOKEN`. Documented purpose: "CI pipelines, scripts, or other environments where interactive browser login isn't available."
- It "authenticates with your Claude subscription", so usage lands in the same shared pool above. It cannot establish Remote Control sessions or fetch claude.ai connectors. Locally configured MCP servers still work.
- `--bare` mode does not read it; use `ANTHROPIC_API_KEY` there.
- Precedence: `ANTHROPIC_API_KEY` outranks `CLAUDE_CODE_OAUTH_TOKEN`, and in `-p` mode the API key "is always used when present". A stray API key in the sandbox environment silently moves a run onto metered billing.
- One token is one account. N containers with the same token share one pool; nothing in the docs gives per-token or per-container allowances. **UNVERIFIED** whether many simultaneous sessions on one token get extra server-side throttling beyond the shared pool.

## 3. Do the terms permit unattended use?

Not settled by any document. Quotes and weighing:

For:
- Claude Code docs: OAuth "is designed to support ordinary use of Claude Code and other native Anthropic applications", and nothing "prevent[s] an end user from signing in to the unmodified Claude Code binary with their own Claude subscription". Source: Claude Code docs, Legal and compliance (2026-12-03). Depot runs the unmodified binary with Jeff's own token for Jeff's own repos.
- Anthropic publishes `setup-token` explicitly for scripts and CI (Authentication page above).
- The explicit prohibitions target resale and proxying: "Anthropic does not permit third-party developers to ... route requests through Free, Pro, Max, or Ultra plan credentials on behalf of their users" (Legal and compliance); the Usage Policy bans services "that route requests through consumer subscriptions" (Usage Policy, effective 2026-11-12). Depot is single-user and does neither, as long as it stays that way: no other person's work, no shared token.

Against or unclear:
- Consumer Terms (effective 2025-10-08 as shown at fetch; Claude Code docs place Max users under them) prohibit accessing the Services "through automated or non-human means, whether through a bot, script, or otherwise", except "via an Anthropic API Key or where we otherwise explicitly permit it". Whether the documented `setup-token` flow counts as explicit permission is not stated. A reasonable reading is yes for Claude Code itself; **UNVERIFIED** by Anthropic.
- "Advertised usage limits for Pro, Max, and Ultra plans assume ordinary, individual usage of Claude Code and the Agent SDK." (Legal and compliance.) "Ordinary" is undefined. Round-the-clock parallel factory output could be argued as non-ordinary.
- Consumer Terms: accounts and credentials must not be shared or made available to anyone else. Keep the token to Jeff's own machines and sandboxes.
- Enforcement: "Anthropic reserves the right to take measures to enforce these restrictions and may do so without prior notice." The Usage Policy lists throttling, suspension and termination.
- The Agent SDK page says Anthropic does not allow third parties to offer claude.ai login or rate limits for products built on the SDK. Depot should drive the `claude` CLI (as waystation does), not the SDK with a subscription token. Depot is personal, so the third-party clause likely does not apply, but do not blur it.
- The safest path for scaled, always-on use per the docs is an API key (metered billing). The Legal page invites "contact sales" for unclear cases.

Practical stance: personal, moderate, metric-watched use fits the documented intent. Never run Depot as a service for others on subscription tokens, never share the token, and keep an API-key switch.

## 4. What happens at a limit

Messages (Errors page, 2026-12-03):
- `You've hit your session limit · resets 3:45pm`, `You've hit your weekly limit · resets Mon 12:00am`, `You've hit your Opus limit` and `You've hit your Sonnet limit`. "Claude Code blocks further requests until the reset time shown in the message." Session and weekly limits cover all models; switching models helps only for the per-family Opus or Sonnet limits.
- Warning before the wall: `You've used 85% of your session limit · resets 3:45pm`. `/usage` and status-line `rate_limits` fields expose remaining allowance (interactive surfaces; the docs do not say they appear in `-p` output).
- A short throttle is different: `API Error: Server is temporarily limiting requests (not your usage limit)`. Claude Code tells it apart by the absence of the unified quota headers and retries it automatically (up to 10 retries with exponential backoff). Overloaded 529s are retried too.
- Mid-response: `Usage limit reached · wrapping up` can let an in-progress response finish, using a small capped allowance counted toward the weekly limit (Help Center, 2026-10-30).
- Auto-continue after reset exists only in interactive sessions (since v2.1.234; Interactive mode docs) and stops after three continuations. It does not apply to `-p`. Depot must implement its own wait-and-retry.

Headless shape:
- Docs: "Claude Code exits with code 0 on success and a non-zero code when the run fails... When a failure happens inside the run, such as missing authentication, Claude Code prints the failure as the result on stdout." (Headless docs, 2026-12-03.)
- `system/api_retry` stream events carry an `error` category including `rate_limit`, `overloaded`, `billing_error`, `authentication_failed` (Headless docs). A machine-readable early signal while retries run.
- **UNVERIFIED:** the exact non-zero exit code, and the final `result` event's `subtype`, `is_error` and text for a plan-limit stop. The docs do not state them. Do not assume exit code 1. Capture one live limit-hit transcript before coding a classifier.

## 5. How waystation surfaces it today

Read from `jeffrichley/waystation` at commit `1b9e644` (2026-11-06): `src/waystation/agents/claude_code.py`, `src/waystation/results.py`, `docs/research/claude-headless-docker.md`. Not modified.

- `ClaudeCode.command()` runs `claude -p --verbose --output-format stream-json --json-schema ...` and passes `ANTHROPIC_API_KEY` and `CLAUDE_CODE_OAUTH_TOKEN` through. `preflight()` accepts either; if both are present the API key wins (CLI precedence above) and bills metered. Depot should ensure only the intended credential reaches the sandbox.
- `parse()` handles the final `result` event: it emits an Outcome only when `subtype == "success"` and not `is_error`. A limit-hit result therefore yields no `OutcomeReported`. The code comment says an error result "carries none, and the CLI's non-zero exit fails the run as AgentExited (ADR-0019)".
- `results.py`: `AgentExited(exit_code, stdout_tail, stderr_tail, outcome=None)` is a member of the `Failure` union (`TimedOut | AgentExited | OutcomeMissing | OutcomeInvalid | HookRaised | CommandFailed | Refused | Errored`). A limit hit lands as `RunFailed(stage="agent", failure=AgentExited(...))`, per the map's description of `RunFailed`; I read the `Failure` union but not the `RunFailed` definition end to end.
- Gaps for Depot:
  - No rate-limit variant and no reset-time field. The only evidence is the `stdout_tail` and `stderr_tail`. Depot would match `You've hit your (session|weekly|Opus|Sonnet) limit · resets (.+)` over the tails, and treat it as "defer until reset": not a code failure, no immediate retry, no `needs-jeff`.
  - `parse()` ignores `system/api_retry` events, so the `rate_limit` category is invisible. A first-class rate-limit signal is a waystation issue to file (map convention: fix in waystation, never fork).
  - The waystation research doc notes CLIs "emit auth/rate-limit errors as stdout events" and advises preferring stderr, then the last `result`, then the stdout tail (`claude-headless-docker.md`, failure-detail section). Match on those.
  - `fan_out(max_concurrency=N)` has no awareness of a shared pool. After the first limit hit, queued runs will probably fail the same way (inference; I did not read `fan_out`). **UNVERIFIED.** Depot needs a circuit breaker: on the first limit-hit failure, stop dispatching until the reset time.
  - Whether a limit-failed run preserves partial commits is not checked; the map notes `preserved=branch` only for `RunConflicted`.
- Cost guards available: `--max-turns` and `--max-budget-usd` (waystation `max_turns`, `max_budget_usd`). The budget flag uses a client-side API-price estimate, so on a subscription it only proxies run size and does not measure plan usage.

## 6. Recommendations for Depot

1. Concurrency: default 2, config-driven, raised only from measurements. Record per-run `AgentUsage` (tokens, cost estimate) and watch weekly burn in `/usage` during the T0-only phase.
2. Treat a limit hit as a scheduling event: parse the reset time from the tail, pause the whole fan-out, resume after reset. Never mark the Ticket failed or escalate for it.
3. Prefer a cheaper model for implementation runs and reserve the strongest for review, to conserve the shared pool. Check per-model weekly scope before pinning.
4. Pass exactly one credential into the sandbox. Keep an `ANTHROPIC_API_KEY` mode as the escape hatch if the subscription is exhausted or the terms reading turns adverse.
5. Before committing the design, run one live experiment: drive a throwaway repo to the limit with the real `ClaudeCode()` flow and capture the stream-json `result`, exit code and stderr. That closes the two UNVERIFIED items.

## Sources

- Claude Code docs, Authentication: https://code.claude.com/docs/en/authentication (2026-12-03)
- Claude Code docs, Errors (usage limits, 429, retries): https://code.claude.com/docs/en/errors (2026-12-03)
- Claude Code docs, Headless / `-p`: https://code.claude.com/docs/en/headless (2026-12-03)
- Claude Code docs, Interactive mode, "Wait for a usage limit to reset": https://code.claude.com/docs/en/interactive-mode (2026-12-03)
- Claude Code docs, Legal and compliance: https://code.claude.com/docs/en/legal-and-compliance (2026-12-03)
- Claude Code docs, Agent SDK overview: https://code.claude.com/docs/en/agent-sdk/overview (2026-12-03)
- Help Center, Use Claude Code with your Pro, Max, or Ultra plan (2026-10-30): https://support.claude.com/en/articles/11145838
- Help Center, What is the Max plan? (2026-10-30): https://support.claude.com/en/articles/11049741
- Help Center, How do usage and length limits work?: https://support.claude.com/en/articles/11647753
- Help Center, Manage usage credits for paid Claude plans: https://support.claude.com/en/articles/12429409
- Consumer Terms of Service (effective 2025-10-08): https://www.anthropic.com/legal/consumer-terms
- Usage Policy (effective 2026-11-12): https://www.anthropic.com/legal/aup
- waystation at 1b9e644: `src/waystation/agents/claude_code.py`, `src/waystation/results.py`, `docs/research/claude-headless-docker.md`
