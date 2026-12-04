# Coding standards

Read this when **reviewing** a diff, with the ticket and the PR description beside it.
Every rule here is a judgement call: something a person has to weigh against the change
in front of them. A rule a tool can decide lives in the gate (`just check`) instead, and
leaves this file the day the gate learns it.

Hold the **diff** to these rules, not the code around it. A breach is a finding; cite
the rule by its bold name.

## Words

- **The glossary holds everywhere.** `GLOSSARY.md` defines the words. Code, comments,
  docstrings, the README and user-visible text use each word in its glossary sense and
  no other. A new concept gets its entry in the PR that introduces it.
- **A changed rule is changed everywhere it is stated.** When a behaviour change moves
  what a glossary entry or a module docstring says, every other place stating the old
  rule moves in the same PR: docstrings, comments, README, test names, help text.

## Code

- **A suppression says why it is right here.** A `# noqa` or `# type: ignore` with no
  reason beside it is an unreviewable claim.
- **A dependency arrives with a stated reason.** The PR that adds one says what it buys
  and what it costs.

## Tests

The test rules live in `tests/CLAUDE.md`. Hold every test in the diff to each of them.

## Scope

- **A removed behaviour is named.** When a rewrite drops something the old code did, the
  PR description says so.
