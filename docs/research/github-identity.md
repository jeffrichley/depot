# Which GitHub identity does Depot act as, and how do its tokens stay valid?

Research for depot#4 (map #1). Researched 2026-12-03. Context: Depot runs locally (a poller on one box), on a personal GitHub account (no org), against public repos.

## Answer

Use **one GitHub App**, owned by the personal account and installed on the Watch list repos only. Depot mints a short-lived installation token on the host whenever it needs one, and never hands a token to the sandbox. A fine-grained PAT is the fallback if the App setup is too heavy.

## Comparison

| | Fine-grained PAT (acts as the owner) | GitHub App (installation token) | Separate bot account |
|---|---|---|---|
| Actor on GitHub | the user | `<slug>[bot]` | the bot user |
| PR it opens triggers CI | yes | yes | yes |
| Can enable auto-merge on its own PR | yes (user has write) | yes, if the App has the permissions (see below) | yes, if invited with write |
| No-self-approve rule | Depot's PRs are authored by the owner, so the owner can never approve them; "require N approvals" would deadlock | author is the bot, so the owner can approve | author is the bot, so the owner can approve |
| Token lifetime | chosen: 1-366 days, or none | fixed 1 hour, re-minted from the App key | classic PAT, no expiry needed |
| Refresh story | none until expiry, then manual rotation | mint on demand from the private key (JWT, then installation token) | none, manual rotation |
| Counting Depot's own PRs | author is the owner, so it needs a marker (label or branch prefix) | author query on the bot login | author query on the bot login |
| Blast radius if leaked | the token's repo selection, acting as the owner | one installation, only the granted permissions, 1h | whatever a classic token allows (broad `repo` scope) |

## Findings, with sources

### Which events trigger workflows

- Events triggered by `GITHUB_TOKEN` generally do not create new workflow runs; `workflow_dispatch` and `repository_dispatch` are the exceptions. GitHub recommends a GitHub App installation token or a PAT for triggering workflows. Source: [Triggering a workflow](https://docs.github.com/en/actions/using-workflows/triggering-a-workflow).
- Consequence: Depot runs on the host, not in Actions, so it never uses `GITHUB_TOKEN`. A PR opened with a PAT or an App installation token triggers `pull_request` CI normally. All three options pass this test; the "GITHUB_TOKEN PRs don't trigger CI" trap only bites if Depot were moved into a workflow.

### Auto-merge

- Auto-merge must be enabled on the repository. People with write permission can enable it for a PR. It completes after all required reviews and status checks pass, and the option only appears on PRs that cannot merge immediately. Auto-merge is disabled if someone without write permission pushes to the head branch. Source: [Automatically merging a pull request](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/incorporating-changes-from-a-pull-request/automatically-merging-a-pull-request).
- Consequence: every Watch list repo needs "Allow auto-merge" on and at least one required status check (else the PR merges immediately and the option never appears). The PAT user and the bot (App or account) both need write access.
- Not verified from docs: the exact App permission set for `enablePullRequestAutoMerge` (expected: Pull requests write and Contents write). Confirm on a throwaway repo when building the seam.

### Approval rules

- "Pull request authors cannot approve their own pull requests." Required reviews come from people with write or admin permission. Source: [Approving a pull request with required reviews](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/reviewing-changes-in-pull-requests/approving-a-pull-request-with-required-reviews).
- Branch protection can require that "the most recent reviewable push must be approved by someone other than the person who pushed it". By default, protection rules do not apply to admins unless configured to. Source: [About protected branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches).
- Consequence: Depot's Bar does not use approvals (an LLM review can block, never approve; T0 auto-merges on green checks). So Watch list repos should require status checks, not approving reviews. With a PAT the PR author is the owner, so a "require 1 approval" rule would leave T2 PRs un-mergeable except by admin override; with an App or bot author the owner can approve T2 PRs normally, which suits Escalation (owner reviews, approves, merges).
- Required status checks can be pinned to an App as the expected source ("If the status is set by any other person or integration, merging won't be allowed"). Source: same page. An App identity gives a place to pin the Bar's own check later; a PAT does not.

### Token lifetime

- GitHub App installation token: "The installation access token will expire after 1 hour." It is created by signing a JWT with the App's private key and POSTing to `/app/installations/{id}/access_tokens`. There is no refresh call; you mint a new one (Octokit SDKs regenerate automatically). A token can be scoped to specific repos (up to 500) and never exceeds the installation's grants. Source: [Generating an installation access token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app).
- Fine-grained PAT: expiry is 1-366 days or none (an org or enterprise policy can cap it; a personal account has no such policy). Scoped to resources owned by one selected owner; always read-only on other public repos. Tied to the user and capped by the user's access. Write access to public repos you don't own needs a classic PAT. Source: [Managing your personal access tokens](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens).
- Installation tokens attribute activity to the App; user tokens attribute to the user (and the App, for user-to-server tokens). Apps are not tied to a user account and use short-lived tokens with fine-grained permissions. Sources: [Best practices for creating a GitHub App](https://docs.github.com/en/apps/creating-github-apps/about-creating-github-apps/best-practices-for-creating-a-github-app), [Deciding when to build a GitHub App](https://docs.github.com/en/apps/creating-github-apps/about-creating-github-apps/deciding-when-to-build-a-github-app).

### Foreman's lesson (foreman#607)

- Foreman used one GitHub App per role (planner, reviewer, fixer, worker, orchestrator) so the no-self-approve rule held between roles. Design: `docs/superpowers/specs/2026-07-19-foreman-sandboxed-role-identity-design.md`; registry: `packages/foreman/src/foreman/v4/identity.py`.
- The bug (#607, root cause confirmed in its second comment): the registry reused a cached token until it was within `_REFRESH_SAFETY_SECONDS = 900` of expiry, so a handed-out token could have only 15 minutes left. The token was then frozen into the sandbox (`GH_TOKEN` env and the clone's `origin` URL) for the whole run. A run longer than the remaining life got `401 Bad credentials`. Measured: first attempts never failed; retries launched 15-45 minutes after the previous box prep did, and one 401 landed 47 seconds after the computed expiry. The filer also corrected an earlier overstatement: this does not explain the whole parent ticket, and a separate failure arm was an unrelated Anthropic-side error misclassification.
- The defect is a margin shorter than the longest consumer. Two fixes were named: raise the margin above the max run time, or mint unconditionally per use and skip the cache.
- Depot does not need foreman's per-role bots: the role that would need a distinct identity (a reviewer that approves) does not exist in v1, because the review verdict is only a block signal.

## Recommended strategy

1. **Identity:** one GitHub App on the personal account, installed on the Watch list repos only (installing an App on a user account is the normal case). Starting permissions: Contents write, Pull requests write, Issues write (labels, comments), Metadata read. App id, installation id and private key come from the environment only.
2. **Tokens stay on the host.** waystation does no push or PR; the flow does it on the host. If the clone is made on the host and the sandbox gets a copy, the sandbox never needs a GitHub token. That removes the foreman#607 failure by construction.
3. **Mint at the point of use, not ahead of it.** Put a `TokenSource` behind the GitHub seam: `get()` returns a cached token only if more than 10 minutes remain, else mints. Callers fetch a token per operation (poll, push, open PR, enable auto-merge) and never hold one across an agent run. The cache margin only has to exceed one API call, because nothing long-lived holds the token.
4. **If a token must enter the sandbox** (for example an agent that runs `gh`): mint it per run, scope it to the one repo, and keep the run timeout below the token's remaining life minus a margin; fail the run as a value if the budget does not fit. Never reuse a cached token on this path.
5. **Counting Depot's PRs:** with the App, `author: app/<slug>` identifies them. Also apply a `depot` label so reverts can be joined to their origin PRs even if the identity changes.
6. **Seam:** the identity is an adapter detail (`TokenSource` plus an author-login string), so a PAT can be swapped in for the fallback, or a GitLab token later, without touching the Bar.

## Trade-offs and fallback

- **App cost:** one-time setup (create the App, install it, store a key), JWT signing code, and an installation lookup per repo. Benefit: the `[bot]` actor makes self-approve and PR counting clean, tokens are 1-hour and scoped, and a required check can be pinned to it.
- **PAT fallback (fastest):** a fine-grained PAT limited to the Watch list repos with Contents, Pull requests and Issues write, set to expire (say 90 days, rotated). Costs: every PR is authored by the owner (counting needs the `depot` label or a branch prefix; the owner cannot approve T2 PRs, so require checks only and merge via the merge button), and the token acts as the owner with a long life.
- **Separate bot account:** rejected. It needs a collaborator invite per repo and, for writing to repos it does not own, a classic PAT with broad scope, which is the largest blast radius of the three, plus a second account to maintain.

## Open items for the spec

- Confirm exact App permissions for `enablePullRequestAutoMerge` and for adding labels on a throwaway repo.
- Decide whether T2 repos should require 1 approval (works with the App identity, deadlocks with a PAT).
- Decide whether the `depot` label is created per repo automatically or documented as a setup step.
