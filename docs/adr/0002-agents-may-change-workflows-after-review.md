# Agents may change workflows, after the Assessor reviews them

Depot's App had no `workflows` permission on purpose, so an agent could not edit CI to make itself pass, and a series that touched `.github/workflows/**` was never pushed (#52): Jeff got the files and a patch. We reverse that: an agent may change workflows, and the Assessor reviews the change before any workflow runs. Jeff's reasoning: reviewers exist to catch nefarious changes, and the goal is to trust the flows and need Jeff only for big, real things.

The order is what makes it safe. GitHub runs a PR's edited workflow the moment the PR opens, before a reviewer looks, but a branch with no PR runs nothing in the watched repos. So the series is pushed with no PR, reviewed there, and only a cleared change opens its PR (or, for a Resolver run, is force-pushed to the PR; that goes through a throwaway review branch first, since a push to the PR's branch would run the workflows). A flagged change never reaches a PR: its branch is deleted and Jeff gets the reasons and the patch, as before.

## Decisions

- The review covers `.github/workflows/**` and local composite actions (`.github/actions/**`): a workflow runs its PR's version of an action as soon as the PR opens, so an action is as much CI as a workflow. GitHub's own push refusal covers workflows only, so the fallback is tied to those.
- The review's verdict is a new field, `ci_integrity` (`not_touched`, `preserved`, `weakened`), not a `risk_flags` entry: a flag already means "send to Jeff whenever the diff touches the area", the opposite of what a reviewed workflow change needs. A field also lets the Bar demand an explicit `preserved` for a diff that touches workflows. The export schema gains `verdict.ci_integrity`; `schema_version` is 3.
- Workflow files leave the default Protected list; the rest of `.github/` stays Protected. A `weakened` verdict is T2 in the Bar, the backstop if one gets past the pre-PR review.
- The pre-PR review asks only the CI integrity question. The Bar still judges the opened PR whole, so a workflow ticket costs two Assessor runs.
- The refusal path stays as the fallback when GitHub refuses the push (the App lacks `workflows`): `depot check` warns, and the change escalates with its patch.

## Consequences

- Depot's App needs `workflows: write`. That permission lets an agent's push alter what runs with the repo's secrets, so the review is now the control, not the permission, and the Playbook's CI integrity section is security-relevant: a change to it is reviewed like code.
- The guarantee rests on the watched repos' workflows never triggering on a push to a non-default branch. A new watched repo must be checked for that.
- A cleared review binds to the pushed head; a rebase onto a moved default branch before a Resolver's later force-push keeps the series' own diff but is not re-reviewed.
