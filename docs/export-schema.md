# `depot export` schema

```
depot export --since <ISO date> [--repo <owner/name>] [--config FILE]
```

JSON lines on stdout, one record per line, for `jeffrichley/quality-loop`'s nightly collection. Run it with GitHub credentials in the environment and the host config (the Watch list) on disk, like `depot status`.

**Current `schema_version`: 3.** (2 added `script_rules_fired` to `pull_request`; 3 added `verdict.ci_integrity`.) Every record carries it. A change to a record's fields (adding, removing, renaming or re-typing one, or changing what a value means) bumps it; a reader should refuse a version it does not know.

## Options

- `--since` (required): an absolute ISO date or time, such as `2026-12-01` or `2026-12-01T06:00:00Z`. A value with no zone is UTC. A relative window (`30d`) is refused with exit 2: `depot status --since 30d` is the rolling window, and a collector resumes from its last night's date.
- `--repo`: only this Watch list repo (else exit 2). It narrows `tier_counts`, `pause` and `pull_request`; the `watch_list` record always names the whole Watch list.
- Exit 0 on success; 1 when GitHub could not be read, with **nothing printed** (a partial history is never taken for a whole one); 2 for an invalid config or option.

## What `--since` selects

A PR is exported when GitHub says it was updated at or after `--since`: opened, merged, closed, labelled, commented on, or struck later. A PR's outcome (a revert, an Incident) can land weeks after it merged, so a collector should **upsert records by `(repo, pr)`**, newest `updated_at` winning, rather than append. Depot's own comments and labels also move `updated_at`, so a PR can reappear with no change a person made.

## Order

Same input, same output, byte for byte: records are grouped by `kind` in the order below; repos are sorted by name, PRs by number, Pauses by opening time.

1. `watch_list` (one)
2. `tier_counts` (one per repo)
3. `pause` (per repo)
4. `pull_request` (per repo)

## Records

Times are UTC ISO 8601. A field GitHub cannot give is `null`; see "Nulls" below.

### `watch_list`

| Field | Meaning |
| --- | --- |
| `repos` | Sorted repo names Depot takes Tickets from (host config; GitHub cannot say) |

### `tier_counts`

What `depot status` shows per repo, for cross-checking your own recomputation. Counted over PRs merged at or after `since`.

| Field | Meaning |
| --- | --- |
| `repo`, `since` | The repo and the `--since` instant |
| `by_tier` | `t0`, `t1`, `t2`, each: `merged`, `reverts`, `incidents`, `over_escalation`, `conflicts`, `resolved_merged`, `resolved_struck`, `clean_merged`, `clean_struck` |

### `pause`

| Field | Meaning |
| --- | --- |
| `repo`, `url` | The repo and its Pause issue |
| `opened_at`, `closed_at` | When the Pause opened; when Jeff cleared it (`null` while open) |
| `strike_prs` | Numbers of the PRs the Pause names, sorted |

Pauses are listed when their issue was updated at or after `since`.

### `pull_request`

One per Depot PR (head branch `depot/<ticket>-<run id>`).

Identity

| Field | Meaning |
| --- | --- |
| `repo`, `pr`, `ticket`, `branch`, `run_id` | From the PR and its branch name |
| `created_at`, `updated_at` | PR timestamps |
| `merged_at`, `merged_by` | `null` if unmerged. `merged_by` is the login: the Depot App bot (`...[bot]`) for auto-merges, otherwise a person |
| `closed_unmerged` | Closed without merging |

Tier and how it was reached

| Field | Meaning |
| --- | --- |
| `tier` | `t0`, `t1`, `t2`: the Tier label, or `null` while the Bar has not classified the PR (it cannot merge) |
| `tier_marked` | `false` when `tier` is `null` |
| `deciding_path` | The rule that settled the Tier: `pause`, `auto_merge_off`, `edited_ticket`, `no_files`, `protected_path`, `suppression`, `t0_rule`, `assessor`, `fail_closed`. With several rules stacked, the first that fired (in that order, up to `suppression`). `auto_merge_off` is no longer written: observe mode (`auto_merge = false`) holds the merge but leaves the Tier and its deciding rule alone (an older record may still say it, with `tier` `t2`). Under observe mode the Assessor judges every unpaused PR whatever else fired, so `verdict` is set even where a rule or T0 settled `tier` |
| `script_rules_fired` | A rule fired (Protected path, suppression, edited Ticket, no files, Pause), so the PR was T2 whatever the mode. Lets a report separate PRs the Assessor alone would have judged from those a script rule held. `null` for a decision from before it was kept |
| `playbook_sha`, `model` | Only when the Assessor judged |
| `image_tag` | The Sandbox image of the run |
| `classified_sha` | The head the Tier holds for |

The Tier can change after the decision (the lane sends a failing PR to T2), but only upward: Depot never lowers one. `tier` is current; `deciding_path`, `verdict` and the fields above describe the Bar's original decision.

Verdict (`null` unless the Assessor returned a usable verdict)

| Field | Meaning |
| --- | --- |
| `verdict.ticket_match` | `full`, `partial`, `none`, `ticket_unclear` |
| `verdict.scope_creep` | `none`, `minor`, `major` |
| `verdict.test_integrity` | `clean`, `suspicious`, `gamed` |
| `verdict.test_adequacy` | `adequate`, `thin`, `missing` |
| `verdict.risk_flags` | List of the Assessor's risk flags |
| `verdict.complexity` | `low`, `medium`, `high` |
| `verdict.findings` | `{blocker, major, minor}` counts |
| `verdict.escalate` | The Assessor asked for T2 |
| `verdict.ci_integrity` | `not_touched` (no workflow file changed), `preserved`, `weakened` (the Playbook's CI integrity check). A decision from before it existed reads `not_touched` |
| `assessor_attempts` | Tries used: 2 means the retry ran (`null` when the Assessor was not asked) |
| `assessor_timed_out` | The run timed out (`null` when the Assessor was not asked) |

Outcome

| Field | Meaning |
| --- | --- |
| `strikes` | List, a revert then an incident if both: `kind` (`revert`, `incident`), `source_url` (the revert commit or PR; the issue naming an incident; `null` when none), `struck_at` (when Depot or Jeff marked it, which is not when it was reverted; for an issue-linked incident, when the issue opened), `detected` (Depot found the revert itself; `false`: Jeff marked it) |
| `escalated_at` | Last time the PR got `depot:needs-jeff` (`null` if never) |
| `commits_after_escalation` | Commits after `escalated_at`, or after the PR opened if none; `null` for a PR that is neither T2 nor escalated |
| `over_escalation` | Merged T2 with `commits_after_escalation == 0`: Depot's own rule, as `depot status` counts it |
| `resolver_runs`, `resolved` | Resolver runs started on the PR; whether Depot marked it resolved |

## Nulls

Depot keeps no database; the Assessor's verdict was prose in the why-comment until the **decision marker** (below) was added. So:

- A PR classified before the marker existed, or one the Bar never ran on, has `null` `deciding_path`, `playbook_sha`, `model`, `image_tag`, `verdict`, `assessor_attempts`, `assessor_timed_out`, `script_rules_fired`. Its `classified_sha` is still read from the older `depot:classified` mark when there is one.
- `verdict` is also `null` when no rule needed the Assessor (T0, Protected path, suppression, Pause, edited Ticket, with `auto_merge = true`; under `auto_merge = false` only a Pause skips it) or it failed closed (`deciding_path` says which); `playbook_sha` and `model` are then `null` too.
- `struck_at` is `null` when the label's event is beyond what GitHub keeps.
- Nothing is backfilled: re-run nothing, old PRs stay `null`.

## The decision marker

The Bar writes, after the why-comment's text, one line:

```
<!-- depot:decision {"tier":"t1","path":"assessor","classified_sha":"...","playbook_sha":"...","model":"...","image_tag":"...","verdict":{...},"attempts":1,"timed_out":false,"assessed_tier":"t1","script_rules_fired":false} -->
```

It holds the Bar's `DecisionRecord`: `tier`, `path` (the `deciding_path` values), `classified_sha`, `playbook_sha`, `model`, `image_tag`, `verdict` (the enums above, with `blocker_findings`, `major_findings`, `minor_findings` counts, `escalate` and `ci_integrity`), `attempts`, `timed_out`, `assessed_tier` (the Tier the Assessor's own verdict gave, kept apart from `tier` under `auto_merge = false`; absent when it gave none), `script_rules_fired` (see above). It is one line of JSON with `>` escaped, so it cannot close the comment. A re-stamp of the why-comment keeps it; a marker that does not parse reads as none. Only the GitHub adapter reads or writes it (ADR 0001); the export reads it through the Forge's `read_decision`/`pull_history`.
