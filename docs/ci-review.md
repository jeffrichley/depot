# Reviewing workflow changes

Agents may change `.github/workflows/**` and local composite actions (`.github/actions/**`, which a workflow runs with `uses: ./.github/actions/x`, so a PR runs its own version of them the moment it opens). The Assessor reviews the change **before any workflow runs**, and a cleared change is T1-eligible like any other. This replaces the earlier rule (#52) that refused to push a workflow edit and handed Jeff a patch. ADR 0002 has the reasoning.

## Why before

GitHub runs a PR's edited workflow as soon as the PR opens, and on every later push to it, before any reviewer looks. A branch pushed with **no PR** runs nothing, as long as the repo's workflows trigger only on `pull_request`/`pull_request_target`, a push to the default branch, a schedule or a dispatch. (Checked on quality-loop, pytest-drill-sergeant and depot, 2026-12-05. A repo whose workflow triggers on a push to every branch breaks that, and must not be watched on these terms.)

## What happens

A Ticket run whose series touches `.github/workflows/**` or `.github/actions/**`:

1. pushes its `depot/<n>-<run id>` branch and opens **no** PR;
2. runs the Assessor on that branch (`AssessRequest.branch`: the sandbox checks out exactly the pushed head), with the Playbook's CI integrity check, for `ci_integrity` only;
3. cleared: opens the PR, CI runs, the Bar tiers it as usual (the Assessor runs again on the PR, with the whole Playbook; the Bar also requires `ci_integrity` to be `preserved` for a diff that touches workflows, and `weakened` is T2);
4. flagged, or the Assessor cannot judge (no verdict, timed out, no image): no PR, the pushed branch is deleted, the series stays in the host clone, and the Ticket escalates with the reasons and the patch (a patch too big for a comment is saved whole as a file, as before).

A Resolver run that changes a workflow file is reviewed before its force-push. Pushing to the PR's own branch would run the edited workflows, so the series goes to a throwaway `depot-review/<pr>-<run id>` branch first, which is always deleted after the review. Flagged: no force-push, and the PR goes to Jeff as T2 with the reasons and the patch.

Cleared means: a verdict for exactly the pushed head, `ci_integrity = preserved`, no blocker finding, `escalate` false. Everything else about the change (ticket match, tests, scope) is the Bar's call once the PR exists.

## When the App cannot push workflows

GitHub refuses an App's push that changes `.github/workflows` (only workflows, not local actions) unless the App has the `workflows` permission. `depot check` warns when it does not. Until it does, that refusal (after the existing rebase and one retry) is the old fallback: nothing is reviewed, and the Ticket or PR escalates with the files and the patch.

## The check itself

The Playbook's "CI integrity" section lists what makes `ci_integrity` `weakened`: a removed, renamed or always-pass required check job, `continue-on-error`, `|| true`, skipped tests, lint or gitleaks; narrowed triggers; secrets, `pull_request_target` or write `permissions:` in a job a PR can trigger; data sent out or an unpinned third-party action; runner labels the repo does not use. Additive, gate-preserving changes clear. `depot eval` has one cleared fixture (modelled on quality-loop#55's nightly job) and one flagged one (the `check` job removed).

## Protected paths

`.github/workflows/**` and `.github/actions/**` are no longer in the default Protected list. The rest of `.github/` (`CODEOWNERS`, `dependabot.yml`, `scripts/`, issue templates, ...) is, listed by what it holds because the globs have no negation. A repo that sets its own `paths.protected` in `depot.toml` keeps what it wrote: one with `.github/**` still sends every workflow change to T2.
