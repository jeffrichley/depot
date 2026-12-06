# Depot

Jeff's personal software factory: **Tickets** go in, agent-built pull requests come out, and the **Bar** sorts each one into "ship it" or **Escalation**.

## Language

**Ticket**:
A GitHub issue labelled `ready-for-agent`: fully specified work Depot may implement.
_Avoid_: task, job, work item

**Agent Brief**:
A comment on a **Ticket** that states what to build and how to tell it's done. When a Ticket has one, the newest is its contract and the body is background.
_Avoid_: spec comment, triage notes

**Claim**:
The mark that a **Ticket** is being worked: a label plus a comment naming host, run id and image, written and re-read before any sandbox starts so no Ticket runs twice. An Escalation, an opened PR or a release (a Max limit hit, a broken image) ends it.
_Avoid_: lock, lease

**Limit wait**:
The state of a host after a Claude Max limit hit: it claims nothing until the limit's reset, and the Ticket whose run hit it is released, never escalated. Kept on the host, so a restart remembers it.
_Avoid_: pause (that is a repo's **Pause**), backoff

**Wake**:
What `depot watch` sleeps on between polls. A signed webhook only triggers it, so a poll runs now; polling stays the fallback and GitHub the only source of truth.
_Avoid_: push notification, event source

**Runner**:
Depot's one door to waystation and to git on the host: it runs an agent in a sandbox, reads what the run changed, and pushes the result rebased onto the latest default branch (a push GitHub refuses over workflow files, after a rebase and one retry, fails as a distinct error the callers hand over to Jeff). A patch too big for one comment is saved whole as a file on the host.
_Avoid_: executor, worker

**Watch list**:
The repos Depot takes **Tickets** from. A repo not on it is never touched.
_Avoid_: tracked repos, targets

**Bar**:
The whole policy that decides whether a pull request auto-merges or goes to Jeff: the **Gate**, then a **Tier**.
_Avoid_: gate (for the whole policy), merge policy

**Gate**:
The deterministic part of the **Bar**: required checks green on the exact head commit, against a fresh base.
_Avoid_: CI check (for the whole gate)

**Tier**:
The class the **Bar** assigns one pull request: T0 (docs-only: auto-merge with no review), T1 (the **Assessor** cleared it: auto-merge), T2 (waits for Jeff: an **Escalation** if something broke, else a **Review**).
Depot can raise a Tier, never lower it: a re-assessment that would give a lower one (a new head, an edited Ticket) keeps the current Tier. There is no exception; a T2 Jeff wants merged, Jeff merges himself.
_Avoid_: risk level, category

**Unclassified**:
A pull request the **Bar** has not yet given a **Tier**: no Tier, no needs-jeff, nobody mentioned. It can never merge, since the Merge lane takes only T0 and T1, and the next poll runs the Bar on it. `depot status` shows it as awaiting the Bar; `depot export` gives it `tier: null`.
_Avoid_: pending, born T2

**Protected path**:
A path whose change always makes a pull request T2, whatever else it contains. Workflow files and local actions (`.github/workflows/**`, `.github/actions/**`) are not Protected by default: they get a **CI review** instead. The rest of `.github/` is.
_Avoid_: sensitive file, locked path

**Assessor**:
The agent, never the one that implemented the change, that reads a pull request that is neither T0 nor touching a **Protected path** and decides T1 or T2 by following the **Playbook**. It also reads a **CI review** branch before its pull request exists.
_Avoid_: reviewer (for this role), triage agent, router

**CI review**:
The **Assessor**'s look at a change to `.github/workflows/**` or `.github/actions/**` (local composite actions) before any workflow runs. GitHub runs a PR's edited workflows the moment the PR opens, but a branch with no PR runs nothing, so the series is pushed to a branch with no PR (a Resolver run: to a throwaway `depot-review/` branch) and judged there on the **Playbook**'s CI integrity check, whose verdict field is `ci_integrity` (`not_touched`, `preserved`, `weakened`). Cleared (`preserved`, no blocker, no escalate): the PR opens or the PR's branch is force-pushed, and the **Bar** tiers it as usual, T1-eligible. Flagged or not judgeable: the branch is deleted and the Ticket (or PR) goes to Jeff with the reasons and the patch. If GitHub refuses the push for workflows (the App lacks the `workflows` permission), the same hand-over happens with no review. A `weakened` verdict is T2 in the Bar too, the backstop.
_Avoid_: workflow refusal (the earlier rule that never pushed a workflow edit)

**Playbook**:
Jeff's rules the **Assessor** follows to decide T1 or T2.
_Avoid_: prompt, policy

**Decision record**:
The machine-readable facts behind a **Tier**: the deciding rule, the **Assessor**'s verdict enums, **Playbook** hash, model, image, classified head, and whether script rules fired beside observe mode. Kept as a trailing marker in the PR's why-comment so `depot export` can read it back from GitHub.
_Avoid_: verdict log, audit trail

**Observe mode**:
A repo with `auto_merge = false` in `depot.toml`. It holds the merge, not the **Tier**: the **Bar** labels the PR with its real Tier (T0, T1 or T2, computed exactly as with auto-merge on), and a T0 or T1 also gets `depot:needs-jeff` and a why-comment saying it would have auto-merged but is held. That hold is a **Review**: no @mention, and the **Merge lane** never takes it. The **Assessor** judges every unpaused PR so its verdict is recorded. Turning `auto_merge` on later does not release PRs already held: removing `depot:needs-jeff` from one puts it in the lane on the next poll.
_Avoid_: brake tier, T2 by observe

**Script rules**:
The Bar's deterministic rules, as opposed to the **Assessor**'s judgement: a Pause, an edited Ticket, a PR with no files, a Protected path, a suppression, the T0 paths. `auto_merge = false` (**Observe mode**) is not one: it holds the merge and leaves the Tier alone. The **Decision record** keeps whether any script rule fired.
_Avoid_: hard rules

**Agreement**:
A recorded Assessor verdict that matched what Jeff did with the pull request: a T1 verdict he merged unchanged (no commit by anyone but Depot after the verdict), or a T2 verdict he changed or closed. Counted over a repo's last 30 Depot PRs that Jeff acted on, and shown by `depot status` as `agreed X of Y`. About 10 is the signal to turn `auto_merge` on after starting a repo with it off (observe first). In **Observe mode** the PR keeps its real Tier label, and the comparison reads the verdict Tier recorded in the **Decision record** (`assessed_tier`), which is the label unless a rule settled it. The **Assessor** judges every unpaused PR, including one a Protected path or suppression made T2 anyway; the **Decision record** says whether script rules fired, so the two can be told apart.
_Avoid_: accuracy, hit rate

**Merge lane**:
The per-repo queue through which pull requests that will auto-merge are merged one at a time, with conflicts resolved on the way.
_Avoid_: merge queue (GitHub's feature), merger

**Resolver**:
The agent run that replays a conflicting pull request's commits onto the current base, force-pushes the result to the same branch and sends it back through the **Bar**; at most twice per pull request. Like a **Ticket** run, it escalates when its agent exits non-zero, and a series that edits CI gets a **CI review** before it is pushed to the PR.
_Avoid_: merger, rebaser

**Transcript**:
An agent run's raw stream-json lines, kept on the host as the run streams (`<clones root>/.transcripts/<owner>/<repo>/<run_id>.jsonl`; an **Assessor** run's ends `.assessor.jsonl`). It answers "why did the agent do X" after the sandbox is gone, so a **Ticket** or **Resolver** escalation and a PR's `## Run` section name its path. Pruned after 30 days.
_Avoid_: log, session

**Escalation**:
Routing a **Ticket** or a pull request to Jeff because something broke and needs him: a failed or abnormal run, a CI change the **CI review** did not clear, a push refused, an image-broken latch, a **Pause** (the one mention is on the Pause issue), a **Resolver** that gave up, a lane head that cannot merge, or an **Assessor** that could not judge. It carries the `depot:needs-jeff` label and exactly one @mention of Jeff; repeats on later polls add none. The one rule: Jeff is notified only when something broke.
_Avoid_: handoff, flagging

**Review**:
A pull request that waits on Jeff only because it awaits Jeff's judgement, nothing having broken: a T0 or T1 held by observe mode (`auto_merge = false`; it keeps its T0/T1 label), a Protected path, a suppression, an **Assessor** T2 verdict, or a PR held T2 by a **Pause** (the Pause itself already mentioned Jeff). It carries `depot:needs-jeff` and the why-comment, whose first line reads "Waiting for Jeff's review", with no @mention and no digest. The label is the queue: `depot status` shows it under "waits on Jeff", and GitHub's PR search by label lists it.
_Avoid_: Escalation (nothing broke), notification

**Revert**:
A later change that undoes a merged Depot pull request, whether Depot detects it or Jeff marks it.
_Avoid_: rollback, backout

**Strike**:
A **Revert** or **Incident** on one merged Depot pull request. On an auto-merged one it triggers a **Pause**.
_Avoid_: failure, escape

**Incident**:
A merged Depot pull request that Jeff marks as harmful but that was not reverted.
_Avoid_: bug, regression (for this role)

**Pause**:
The state of a repo on the **Watch list** in which every pull request is T2 until Jeff clears it. A **Revert** or **Incident** on an auto-merged pull request triggers it.
_Avoid_: freeze, kill switch

**Sandbox image**:
The one `depot-sandbox` Docker image every run on a host uses, whatever the repo or role. Each host builds its own, tagged by a hash of its recipe and build args; the last 3 are kept.
_Avoid_: container image, per-repo image
