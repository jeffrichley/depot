# What makes GitHub auto-merge sound for an agent PR?

Resolves depot#3. Sources are GitHub's own docs (the `github/docs` content repo, which renders docs.github.com), the `gh` CLI source, the GitHub GraphQL schema, and the live config of one repo read without changes. Claims not backed by a source are marked **UNVERIFIED** and become tests (see "Soundness tests").

Terms are from the Depot GLOSSARY: the **Gate** is "required checks green on the exact head commit, against a fresh base"; the **Bar** is Gate then Tier.

## Answer in brief

1. No single GitHub setting gives the Gate. It takes four pieces together: a **ruleset** (or branch protection) that requires the check, the check **pinned to an expected source app**, **strict** ("up to date") mode, and **auto-merge** as the trigger. Strict mode only makes GitHub refuse a stale PR. It does not refresh it, so Depot must update the branch and let CI re-run.
2. **Merge queue is not available for Depot v1.** It is the only mechanism that tests the actual merge result, but it is limited to organization-owned repos. Personal repos get strict mode instead.
3. Pinning the source app does not pin *what the check runs*. An agent that can edit `.github/workflows` can make a required Actions check trivially green. That is why CI/`.github` edits are T2, and why the stronger option is a required check that Depot's own App posts from config outside the PR.

## 1. What each mechanism guarantees

### Required status checks (rules or branch protection)

- Required checks must pass on the **latest commit SHA**. "Checks from earlier commits don't satisfy the requirement." [troubleshooting-required-status-checks]
- Success states are `success`, `skipped` and `neutral`. [same] **Consequence:** a required job that is skipped (path filters, `if:` conditions) counts as passing. The required check must be an always-running aggregate job.
- A required check must have completed successfully in the chosen repository during the past seven days. [same]
- "If a check and a commit status have the same name, both must pass." [same]
- Only workflow runs triggered by `push`, `pull_request`, `pull_request_review` or `pull_request_target` are evaluated for a PR. [same]
- A check may be reported by anyone with write: "Any person or integration with write permissions to a repository can set the state of any status check in the repository." [about-protected-branches, available-rules-for-rulesets]

### Expected source app (pinning)

- When adding a required check you can select an app as the expected source; "If the status is set by any other person or integration, merging won't be allowed." With "any source" it is not enforced. [available-rules-for-rulesets]
- The app must be installed on the repo with `statuses:write`, must have recently submitted a check run, and must be tied to a check already in the ruleset. [available-rules-for-rulesets]
- In the GraphQL schema this is `RequiredStatusCheckInput.appId`: "Omit this value to use whichever app has recently been setting this status, or use 'any' to allow any app to set the status." [GraphQL schema] Set it explicitly.
- Pinning blocks a *spoofed* status, which matters because a write-capable agent token can post statuses. It does not control what the legitimate app runs (see section 3).

### Strict ("require branches to be up to date")

- Strict: "The topic branch must be up to date with the base branch before merging." Loose: "Status checks may fail after you merge your branch if there are incompatible changes with the base branch." [available-rules-for-rulesets, about-protected-branches]
- This is foreman #613: `mergeStateStatus=CLEAN` means "no merge conflict", not "the merge result passes". #284 and #282 were 2 and 5 commits behind with green CI, while a merged PR had removed a function or made a field required. Strict mode makes GitHub refuse to merge those. It does **not** update the branch. Someone must run Update branch (`gh pr update-branch`), which pushes a new head and re-runs CI.
- Approvals can go stale too: "Dismiss stale pull request approvals" dismisses on a push or Update branch. [about-protected-branches]

### Auto-merge

- "Auto-merge merges a pull request automatically after all required reviews and status checks pass." It needs the repo setting "Allow auto-merge". People with write permission can enable it. [automatically-merging-a-pull-request, managing-auto-merge]
- It is disabled only when "someone without write permissions pushes new changes to the head branch or switches the base branch." [same] **Consequence:** an agent with write access can push again after auto-merge is armed, and auto-merge stays armed. Required checks re-run on the new head, so the Gate still holds. But the **Tier** decision was made on the old diff.
- Auto-merge only defers the merge until requirements are met. If the branch has no required checks, there is nothing to wait for (**UNVERIFIED** that it then merges at once; test it). The Gate lives in the required checks, not in auto-merge.
- `gh pr merge --auto`: "Automatically merge only after necessary requirements are met". `--match-head-commit SHA` requires the head to match. `--admin` merges a PR that does not meet requirements. `--auto`, `--disable-auto` and `--admin` are mutually exclusive. [cli/cli `pkg/cmd/pr/merge/merge.go`]
- GraphQL `enablePullRequestAutoMerge` takes `expectedHeadOid` ("The expected head OID of the pull request"). `mergePullRequest` takes `expectedHeadOid` too ("if omitted, no check is performed"). [GraphQL schema] Whether auto-merge honors `expectedHeadOid` after a later push, and whether `gh pr merge --auto --match-head-commit` forwards it, are **UNVERIFIED**; see test 6.

### Rulesets vs branch protection

- They "work alongside each other, and all applicable rules are enforced." Multiple rulesets aggregate, and the most restrictive version of a rule applies. [about-rulesets]
- Rulesets add: several per branch, an Evaluate enforcement mode (dry run with Rule Insights), and rules visible to anyone with read access. [about-rulesets]
- Branch protection: by default "restrictions ... don't apply to people with admin permissions"; "Do not allow bypassing" applies them to admins. [about-protected-branches]
- Rulesets use an explicit bypass list (admins, write/maintain roles, teams, apps, deploy keys). [rulesets-bypass-step] Whether the list defaults to empty for a personal repo is **UNVERIFIED**; test 8.
- Branch-protection bypass lists exist only for org-owned repos: "Actors may only be added to bypass lists when the repository belongs to an organization." [about-protected-branches]

### Merge queue

- It builds a temporary `merge_group` branch from the latest base plus the PRs ahead, and merges only when the required checks pass on that combined commit. That is the one mechanism that validates the real merge result (the #613 case). [managing-a-merge-queue]
- CI must trigger on `merge_group`, or the queue waits for checks that never report. [same]
- **Availability:** "any public repository owned by an organization, or ... private repositories owned by organizations using GitHub Enterprise Cloud." [gated-features/merge-queue] Personal repos are out.
- On a queue-required branch, `gh pr merge` adds the PR to the queue if checks passed, else enables auto-merge. `--admin` bypasses the queue. [cli source; merging-a-pull-request-with-a-merge-queue]

## 2. Foreman failures and what prevents each

| Failure | What happened | Prevented by |
| --- | --- | --- |
| #608: ImplApproved with CI red | The reviewer approved a PR while `quality` was failing. The approval never consulted the check run. | A required check on the ruleset. A red head SHA is then refused by GitHub itself, whatever any agent or role approved. The control lives in GitHub, not in role logic. |
| #613: green CI on a stale base, `CLEAN` | Green ran against a base 2 to 5 commits old. A merged PR had removed or changed what the branch still used. | Strict mode refuses a PR that is behind. Depot then updates the branch and waits for the re-run (foreman's option 1, refresh and re-verify, with GitHub enforcing it). Only a merge queue tests the true merge result, and it is unavailable on personal repos. Residual: another PR can land between the re-run and the merge; strict refuses that merge too (the PR is behind again), so the race costs a retry, not a bad merge. |

#613's acceptance property ("the approving check run must be one that executed against a commit whose tree includes current main") is what strict mode enforces at merge time, checked by GitHub rather than by Depot's roles.

## 3. Keeping required-check config out of the agent's reach

- Editing rulesets needs repository **Administration: write**: the REST endpoints `POST/PUT /repos/{owner}/{repo}/rulesets` are listed under that permission. [permissions-required-for-fine-grained-personal-access-tokens, permissions-required-for-github-apps] Give the agent token Contents and Pull requests only. No Administration, no admin role.
- Auto-merge is enabled by a token with write. That token must not be admin, otherwise `--admin` is available.
- For branch protection set `enforce_admins` so even admins are bound. For rulesets keep the bypass list empty.
- **Gap that pinning does not close:** an Actions check for a `pull_request` run uses the workflow file from the PR's own branch (**UNVERIFIED** against a primary source here; test 7 proves it). An agent that can push workflow edits can weaken the check while the app pin (Actions) is still satisfied. Options:
  - Treat any change under `.github/`, and the files that define the gate (test config, `conftest.py`, the Bar config), as T2. This is already the map's Bar decision.
  - The ruleset "Require workflows to pass before merging" runs a workflow from a source repo the PR cannot edit, but it is configured in organization settings [available-rules-for-rulesets]. Not available for personal repos.
  - Have Depot's own GitHub App post the required check and pin that app as the source, so the check logic lives outside the PR. Costs an app and a runner; the strongest option for personal repos.
- Rulesets set to Evaluate do not enforce (dry run only). Confirm enforcement is Active. [rulesets-about-enforcement-statuses]

## 4. Observed: a repo configured today (pytest-drill-sergeant)

Read-only via `gh api`, nothing changed:

- Rulesets: none (`[]`). Classic branch protection on `main`: required check `check` pinned to `app_id 15368` (GitHub Actions), `strict: true`, `enforce_admins: true`, 0 required approvals, dismiss stale reviews, conversation resolution required, no force pushes or deletions.
- That is already the Gate shape (pinned source, strict, admin-bound). The remaining risk is the workflow-edit gap above, plus the repo being personal (no queue).
- Rules layer, so Depot can add a ruleset on top of existing protection without removing it.

## Recommended combination (personal repos, v1)

1. Ruleset or branch protection on `main`: PR required, one always-running aggregate check, source app pinned explicitly, strict on, force-push and deletion blocked, admins bound (`enforce_admins` or empty ruleset bypass), enforcement Active.
2. Arm auto-merge through GraphQL `enablePullRequestAutoMerge` with `expectedHeadOid` set to the SHA that was classified. Re-classify and re-arm on any new head.
3. Depot, not GitHub, performs Update branch when the PR is behind, then waits for the re-run. Alert on a PR that stays BEHIND.
4. Agent token has no Administration permission and is not an admin user. Changes to rulesets and workflows are always T2.
5. If T2-on-`.github/` proves insufficient, move the required check to a Depot-owned App. Revisit merge queue only if Depot ever targets org-owned repos.

## Soundness tests Depot must run first

Run each against a throwaway repo configured as above, and record the observed result.

1. **Red check blocks.** PR whose required check fails; `gh pr merge --auto`. Expect: never merges. (#608)
2. **No required check.** Remove the required check and arm auto-merge. Observe whether it merges at once. Proves the Gate is the checks, not auto-merge.
3. **Skipped counts as success.** Make the required job skippable (path filter or `if:`). Expect it to pass when skipped; confirm the aggregate job always runs.
4. **Spoofed status.** With the agent token, post a `success` commit status with the required context via the API. Expect: blocked when the source app is pinned; merges when not pinned.
5. **Stale base (the #613 case).** PR A deletes a function; PR B (older base, green) still calls it. Merge A, then arm B. Expect: B is BEHIND and blocked; after Update branch and re-run, B fails. Confirm `mergeStateStatus` shows `BEHIND`, not `CLEAN`.
6. **Push after arm.** Arm auto-merge, then push a new commit with the agent token. Expect: stays armed, checks re-run on the new head. Then arm with an old `expectedHeadOid`, push, and confirm it does not merge.
7. **Workflow tamper.** The agent edits the workflow so `check` is `exit 0`. Expect: it goes green and merges unless the Bar routes it to T2. Validates the T2 rule or the App-posted check.
8. **Admin and bypass.** With the agent token: try `gh pr merge --admin`, editing the ruleset (expect 403) and disabling `enforce_admins`. Expect all refused. Confirm the ruleset bypass list is empty by default on a personal repo.
9. **Seven-day rule.** Rename the required check so it has not run recently; expect the PR stays blocked waiting for it, not silently merged.
10. **Evaluate vs Active.** Confirm the ruleset is Active: a violating PR must be blocked.

## Sources

- docs: `content/pull-requests/how-tos/merge-and-close-pull-requests/{automatically-merging-a-pull-request, merging-a-pull-request-with-a-merge-queue, troubleshooting-required-status-checks}.md`
- docs: `content/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/{about-rulesets, available-rules-for-rulesets, creating-rulesets-for-a-repository}.md`, `.../configuring-pull-request-merges/{managing-a-merge-queue, managing-auto-merge-for-pull-requests-in-your-repository}.md`, `.../managing-protected-branches/about-protected-branches.md`
- docs reusables: `data/reusables/gated-features/merge-queue.md`, `data/reusables/repositories/{rulesets-bypass-step, rulesets-about-enforcement-statuses}.md`
- docs: REST pages "Permissions required for fine-grained personal access tokens" and "Permissions required for GitHub Apps"
- cli/cli: `pkg/cmd/pr/merge/merge.go`
- GitHub GraphQL schema introspection: `EnablePullRequestAutoMergeInput`, `MergePullRequestInput`, `RequiredStatusCheckInput`
- foreman issues #608 and #613
