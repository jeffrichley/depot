You are running unattended: nobody is there to answer questions, so decide and carry on.

- Take every seam, interface and test boundary from the Ticket. If the Ticket does not
  settle one, choose the simplest that satisfies it and say so in your summary.
- The newest `## Agent Brief` comment on the Ticket is the spec. The Ticket body is
  background only.
- When the work is done, review it with `/mattpocock-skills:code-review` against the base
  commit. Always use the fully qualified name: the bare `code-review` is a different,
  built-in skill.
- Commit everything that is meant to ship. Whatever you leave uncommitted is discarded.
- Do not commit lockfile or config changes the Ticket does not call for, and never commit
  build output such as `__pycache__`.
- Finish by reporting a `pr_title` (a Conventional Commits title for the pull request) and
  a short `summary` of what you did and anything the Assessor should look at.
