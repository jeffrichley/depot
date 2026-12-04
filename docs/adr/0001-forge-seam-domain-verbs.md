# The Forge seam speaks domain verbs, not forge primitives

Depot talks to GitHub only through one `Forge` protocol whose methods are domain verbs (`list_tickets`, `claim_ticket`, `open_pr`, `gate_status`, `arm_merge`, `find_reverts`, `escalate`, ...), with `GitHubForge` the only v1 implementation; label names, comment formats and branch naming live in the adapter, never the core. We chose this over a thin client (`add_label`, `create_pr`) so a later GitLab adapter can map each verb onto that forge's own mechanisms without the core changing, and so the core can be tested against an in-memory `FakeForge` that holds domain facts rather than labels.

## Consequences

- GitHub-only guarantees (merge only the classified head SHA, strict required checks) are postconditions of the protocol, not capability flags: a forge that can't meet them gets no adapter.
- Plain git (clone, push, force-push) stays outside the seam and uses a credential the Forge supplies.
- One contract suite runs against both `FakeForge` and `GitHubForge` (on a throwaway proving-ground repo, outside the PR gate) so the fake can't drift.
