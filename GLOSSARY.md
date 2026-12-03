# Depot

Jeff's personal software factory: **Tickets** go in, agent-built pull requests come out, and the **Bar** sorts each one into "ship it" or **Escalation**.

## Language

**Ticket**:
A GitHub issue labelled `ready-for-agent`: fully specified work Depot may implement.
_Avoid_: task, job, work item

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
The class the **Bar** assigns one pull request: T0 (auto-merge), T1 (auto-merge unless the review flags it), T2 (**Escalation**).
_Avoid_: risk level, category

**Escalation**:
Routing a pull request to Jeff: the `needs-jeff` label plus a notification.
_Avoid_: handoff, flagging
