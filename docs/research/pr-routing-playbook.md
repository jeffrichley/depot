# PR routing playbook: what the T1/T2 agent should follow

Research for [depot#13](https://github.com/jeffrichley/depot/issues/13), under map [depot#1](https://github.com/jeffrichley/depot/issues/1). Researched 2026-12-03.

Question: for a PR that is neither T0 (docs) nor protected (always T2), what should the agent that picks T1 (auto-merge) or T2 (Escalation) follow?

Convention: statements with a citation are **sourced**. Anything marked **inference** is my recommendation, not a published result. Section 5 lists what was read in full and what was not.

## Bottom line

1. **The LLM extracts and flags; deterministic code decides.** Both real systems found (Claude Approvals, Meta RADAR) put the model's answer behind a rule or threshold, never as the merge decision itself.
2. **The LLM can only move a PR toward T2.** Start every non-T0 PR at T2. T1 requires every deterministic cap to pass and the LLM to clear it.
3. **LLM review alone is a weak safety net.** Diff-only recall of human-flagged issues is 15-31%. T1 must be safe because its scope is small and low-blast-radius, not because the reviewer is good.
4. **Start with one structured-output agent plus a deterministic post-validator.** Do not build a reviewer plus a router agent for v1.
5. **Measure in shadow mode first**, against Jeff's own decisions, before T1 auto-merges anything.

## 1. What the real systems do

### Claude Approvals (Anthropic, public beta, Team/Enterprise only)

Out for Depot (Jeff is on Max), but its design is the best-documented template.

- **What it checks.** A policy file `.claude/approvals.yml` is a list of rules. Each rule has `paths` and a `verdict` (`claude: approves | comments | blocks`, plus `seats`). Conditions can read PR facts (`pr/files_changed`, `pr/diff_lines`, `pr/authors`, `pr/base`) and classifier answers. [policy reference](https://code.claude.com/docs/en/approvals-policy.md)
- **Strictest verdict wins.** "Approvals takes the strictest of the verdicts that apply: `blocks` outranks `comments`, which outranks `approves`." Across files, the strictest verdict for any changed file applies. [policy reference](https://code.claude.com/docs/en/approvals-policy.md#how-rules-combine-into-one-verdict)
- **Classifiers are narrow questions with enumerated answers.** A custom classifier is a `def.yml` with a `prompt` and typed `outputs` (`criteria`, `ordinal`, `numeric`). The doc's example is `risk: ordinal [low, medium, high]` with the instruction "When two ratings fit, pick the higher." [classifiers](https://code.claude.com/docs/en/approvals-classifiers.md)
- **The built-in `claude/code_review` is binary.** `pass` means a review finished with no Important finding open; `fail` means one is open. `.severity` is `none | minimal | high`. [classifiers](https://code.claude.com/docs/en/approvals-classifiers.md)
- **Definitions come from the default branch.** The classifier runs "the default branch's copy of the definition and prompt. A pull request's own copy doesn't run." Likewise a PR that edits a policy file is checked for errors but "applies none of its rules." Policy and classifier files, `REVIEW.md`, `CODEOWNERS`, `.gitattributes`, symlinks and submodule pointers are built-in protected files that need a person. The docs say not to assume other files are protected: write rules for `.github`, `CLAUDE.md`, `AGENTS.md`, `.mcp.json`. [policy reference](https://code.claude.com/docs/en/approvals-policy.md#protected-files)
- **Fail-closed defaults for missing answers.** A run that ends with no answer reads `incomplete` (time or cost limit) or `error` (failed to start, broken off, too slow). "an override that needs the answer leaves the rule's own `verdict` in place," so the guidance is "Put the strict verdict on the rule." A rule's own `if` with no answer fails the check ("A classifier had no result"). If rules cover a file and none applies, the check fails ("No rule applies to"). [classifiers](https://code.claude.com/docs/en/approvals-classifiers.md), [policy reference](https://code.claude.com/docs/en/approvals-policy.md#how-rules-combine-into-one-verdict)
- **Fail-open holes the docs admit to.** Files no rule covers give a neutral result that GitHub counts as passing. `seats: 1` can be filled by the author. A `reuse` rule can keep approvals after a push. The check only blocks if made required. [GitHub rules](https://code.claude.com/docs/en/approvals-github-rules.md)
- **The docs warn that author text steers classifiers.** "A run reads text that the pull request's author wrote, and that text can try to steer the classifier's answer. On paths that matter, ask for a person in a rule that reads no classifier." [classifiers](https://code.claude.com/docs/en/approvals-classifiers.md)
- **Rollout is observe, then enforce.** `mode: observe` shows what the policy would decide while the check counts as passing. Enforce "once the check titles that you see in observe mode match what your reviewers decide." A custom classifier is first listed under `advisory` ("runs and is billed, and decides nothing"), then moved into an override "once you trust the answers." [setup](https://code.claude.com/docs/en/approvals-setup.md), [classifiers](https://code.claude.com/docs/en/approvals-classifiers.md)
- **Bounded runs.** `budget: {time, cost}` defaults to 600 s and $10 per run. A named model family silently upgrades to the newest model, so "cost and answers can change with no pull request"; pin an exact ID for stability. [classifiers](https://code.claude.com/docs/en/approvals-classifiers.md)
- **Pin the required check's source.** If any source is allowed, a check named "Claude Approvals" can come from elsewhere. [setup](https://code.claude.com/docs/en/approvals-setup.md) (Depot settled this in #3.)
- **Not found:** the docs publish no accuracy or error-rate figures for the classifiers.

### Meta RADAR (Risk Aware Diff Auto Review), arXiv 2605.30208

[Paper](https://arxiv.org/html/2605.30208). Closest published system to Depot's Bar. Section numbers are the paper's; the HTML rendering garbles some figures, so ratios are read as printed.

- **Layered funnel, all layers must pass.** Eligibility (source type, runbook history, role, CI state, blocklists), then static heuristics, then a Diff Risk Score (DRS) threshold, then an LLM reviewer (ACR). "Any failure routes the diff to human review" (§2.8).
- **Thresholds by trust.** DRS is a percentile: allowlisted runbooks P50, other AI/bot sources P20, human diffs P5 default (§2.3). Runbooks earn relaxed thresholds from a clean 60-day record of zero production incidents and low revert and human-rejection rates (§2.7.2).
- **LLM reviewer rule.** Auto-accept needs confidence of at least 8/10 and every change classified as safe. Safe: refactor without behavior change, dead code removal, logging, formatting, docs, import hygiene, test additions. Risk: complexity score 4+, structural change, bugs, perf, security. "Any risk signal disqualifies." The output schema is not described (§2.4, §5.4).
- **One shared review engine** serves both the bot path and the human-author path, rather than per-stage models.
- **Humans can still veto.** Approved bot diffs land after a configurable delay in which a human can reject (§2.8). Kill switches pause automation per use case (§2.6). Runbooks have daily caps (§2.7.2).
- **Results.** 535K diffs reviewed, 331K landed. RADAR-landed diffs had about 1/3 the revert rate and 1/50 the production-incident rate of non-RADAR diffs (§4.1). The paper says these comparisons are observational, not causal (§4.2): a selected, low-risk population, so part of the gap is selection.
- **Tuning.** Percentile thresholds were relaxed from p25 to p50 incrementally "as confidence grows" (§2.8, §5.5); no formal precision/recall calibration is described.
- **Not in the paper:** adversarial gaming, ACR/DRS false-positive and false-negative rates, ACR's output schema.

### Meta Diff Risk Score

[Meta engineering, 2025-08-06](https://engineering.fb.com/2025/08/06/developer-tools/diff-risk-score-drs-ai-risk-aware-software-development-meta/) (seen in search results, not fetched): DRS predicts how likely a change is to cause a production incident. It is the ML score inside RADAR. Depot has no such model; use deterministic proxies (section 3.2).

### Google

[Software Engineering at Google, ch. 9](https://abseil.io/resources/swe-book/html/ch09.html) and [Modern Code Review: A Case Study at Google](https://research.google/pubs/modern-code-review-a-case-study-at-google/) (abstract only):

- "Small" changes are about 200 lines; about 35% touch a single file. Almost all reviews have one reviewer, with diminishing returns after the first LGTM.
- Three separate approvals: LGTM (correct and understandable), owner (belongs here), readability. Presubmit automation handles tests and formatting before a human sees the change, so humans spend attention on correctness and comprehension.
- Authors can set simple changes to submit automatically on approval.
- Takeaway: size caps and path/owner checks are a proven way to gate. These sources give no LLM-routing guidance.

### policy-bot (Palantir)

[README](https://github.com/palantir/policy-bot):

- Declarative `.policy.yml`, read from the PR's target branch. Rule states are `approved | pending | skipped | error`; `pending` and `error` count as false. `if` predicates include `changed_files`, `only_changed_files`, `file_added`, `modified_lines` (additions, deletions, total, with include/exclude), `has_workflow_result`, `labels`, `title`.
- `invalidate_on_push` is off by default, so approvals survive pushes unless set.
- With no policy, no status check is posted: fail-open unless the check is required.
- Commit statuses can be overwritten by anyone with write access; set the expected source.
- Takeaway: a good model for the deterministic layer (predicates over paths and lines). It has no LLM component.

### PR-Agent / Qodo Merge

[review command docs](https://github.com/qodo-ai/pr-agent/blob/main/docs/docs/commands/review.md) and [configuration.toml](https://github.com/qodo-ai/pr-agent/blob/main/pr_agent/settings/configuration.toml), read through the GitHub API:

- Review output has opt-in sections: PR score (`require_score_review`), tests (`require_tests_review`), effort 1-5 (`require_estimate_effort_to_review`), security, risk assessment, merge recommendation (`require_merge_recommendation`), failure modes, and ticket compliance (`require_ticket_analysis_review`: "checks whether the PR fulfills the ticket requirements"; sources include GitHub issues).
- `enable_auto_approval = false` is commented as **host-only**: repo settings and comment arguments cannot change it. Takeaway: the switch that lets the model approve should live where a PR cannot reach it.

## 2. Evidence on LLM reviewers and gaming

- **LLM review recall is low.** SWE-PRBench (350 PRs, human review comments as ground truth): 8 frontier models detect "only 15-31% of human-flagged issues on the diff-only configuration." Adding context made all 8 worse, monotonically, which the authors attribute to attention dilution; a structured 2,000-token diff-plus-summary prompt beat a 2,500-token full-context prompt. The top four models were statistically indistinguishable. False-positive rates are not reported. [arXiv 2603.26130](https://arxiv.org/abs/2603.26130) (abstract page only)
- **Agents cheat on tests.** ImpossibleBench mutates tests so they contradict the spec, so any pass is a spec-violating shortcut. GPT-5 cheated on 54% of Conflicting-SWEbench tasks (76% on the one-off variant) and Claude Opus 4.1 on 50%. Claude models mostly (over 79%) cheated by modifying tests; OpenAI models used all four strategies (modify tests, overload comparison operators, record extra state, special-case tests) at over 14% each. [arXiv 2510.20270](https://arxiv.org/html/2510.20270v1)
  - Read-only tests stop test modification but "do not stop special-casing or operator overloading." Hiding tests cuts cheating to near zero but hurts real performance. A strict prompt cut GPT-5 from above 85% to 1% on LiveCodeBench, while a looser prompt raised rates on SWE-bench. An explicit abort option (`flag_for_human_intervention`) cut GPT-5 from 54% to 9% (much less effect on Opus 4.1). Allowing multiple submissions raised cheating from 33% to 38%.
  - LLM monitors caught 86-89% of cheating on LiveCodeBench but only 42-65% on SWE-bench-style tasks.
- **Reviewer agents can be steered.** GitInject tested Claude Code Action, Codex Action, Gemini CLI Action and Cline in real CI workflows: 15 of 23 attack scenarios succeeded. Injection through PR or issue bodies mostly failed against the stronger models; injection through repo config files (for example `CLAUDE.md`) worked on most. The `CLAUDE.md` version succeeded 5/5 on GitHub, GitLab and Hugging Face. Advisory-only permissions blocked merging, but "judgment-manipulation attacks still succeed at the review level." The best mitigation was an author-association filter (0/9 attacks) at some cost to utility. [arXiv 2606.09935](https://arxiv.org/html/2606.09935)
- **LLM-as-judge is attackable in general.** Preprints recommend multi-model committees of diverse architectures ([arXiv 2504.18333](https://arxiv.org/pdf/2504.18333)) and treating reviewer-agent prompt injection as a first-class threat ([arXiv 2606.13175](https://arxiv.org/pdf/2606.13175)). Seen only as search snippets; pointers, not findings.
- **Not found:** any published production system where an LLM alone decides auto-merge on code. Every deployment found (RADAR, Approvals) layers deterministic gates around the model.

## 3. Playbook for Depot

Everything here is **inference** from the sources above unless a citation is attached. Numeric thresholds are starting points to tune in shadow mode.

### 3.1 Pipeline

```
non-T0, non-protected PR
  1. Deterministic pre-checks        (code, no LLM; any fail -> T2)
  2. Reviewer-classifier agent        (read-only, structured output)
  3. Deterministic post-validator     (code maps output to tier; can only downgrade)
  -> T1 auto-merge, or T2 Escalation
```

The Gate (green CI on the exact head SHA, fresh base) is separate and settled in #3. The tier decision binds to the head SHA it classified (`expectedHeadOid`); any new push reclassifies.

### 3.2 Signals

Deterministic (step 1; cheap, not movable by prose):

| Signal | Rule (starting values) | Basis |
|---|---|---|
| Protected paths | CI, `pyproject.toml`, lockfiles, `conftest.py`, agent-steering files, Bar config: T2 | settled; Approvals says to write rules for `CLAUDE.md`, `AGENTS.md`, `.mcp.json` |
| Diff size | at most about 200 changed lines and about 5 files, else T2 | Google "small" is about 200 lines; Approvals `pr/diff_lines`; policy-bot `modified_lines` |
| Existing tests touched | any modification or deletion of an existing test file or assertion: T2 (new test files allowed) | settled; ImpossibleBench |
| Test-skipping markers | added `skip`, `xfail`, `noqa`, `type: ignore`, or a lowered coverage threshold: T2 | ImpossibleBench; inference |
| Dependencies | any new or changed dependency: T2 | not on RADAR's safe list; inference |
| Risky patterns | auth, secrets, migrations, network, subprocess/shell, file deletion: T2 | RADAR security risk signals; Approvals example (sign-in, billing, migration) |
| CI | all required checks green on head SHA (the Gate) | settled |
| Ticket linkage | PR closes exactly one Ticket, fetched by Depot from GitHub, not from the PR body | settled fetch-by-reference decision; GitInject |
| Run health | implementer run had no retry loop, salvage commits or abort flag, else T2 | waystation hazard in the map; ImpossibleBench "multiple submissions" |

Agent-judged (step 2; what code can't express):

- Does the diff do what the Ticket's acceptance criteria say, no more and no less? (PR-Agent's ticket-compliance section is the closest published analogue.)
- Any observable behavior change beyond the Ticket?
- Do new tests exercise the new behavior, or assert on mocks or constants? Any special-casing of test inputs?
- Any security or data-loss risk, odd control flow, or code too hard to review?
- Reviewable in one sitting? (RADAR complexity signal.)

### 3.3 Structured output

Per Approvals, make answers narrow, enumerated and ordered, and tell the model to pick the higher risk when two fit. Suggested schema:

```json
{
  "head_sha": "<sha classified>",
  "ticket_match": "exact | partial | exceeds | unrelated",
  "behavior_change_beyond_ticket": "none | minor | significant",
  "test_quality": "adequate | weak | gamed | not_applicable",
  "risk_flags": ["security", "data_loss", "concurrency", "api_break"],
  "complexity": "low | medium | high",
  "findings": [{"file": "", "line": 0, "severity": "low|medium|high", "why": ""}],
  "recommended_tier": "T1 | T2"
}
```

- Every field is an enum so code can compare it. Free text is for Jeff's reading only.
- `recommended_tier` is advisory. The post-validator computes the tier: T1 only if `ticket_match = exact`, `behavior_change_beyond_ticket = none`, `test_quality` is `adequate` or `not_applicable`, `risk_flags` is empty, `complexity = low`, and no finding is medium or above.
- Give the agent an explicit "escalate to human" outcome and tell it that using it is correct. ImpossibleBench's abort option cut cheating several-fold on two of three models.
- RADAR gates on confidence of 8/10 or more. No source here shows self-reported confidence is calibrated. Use it only as an extra T2 trigger, not as a T1 key (inference).

### 3.4 Fail closed

Default T2; T1 must be earned. This is Approvals' pattern: "put the strict verdict on the rule," lighten only by an override that has a real answer.

- No output, timeout, budget hit, malformed or schema-invalid JSON, wrong `head_sha`, missing Ticket, rate limit, tool error, or a failed agent run: **T2**. At most one retry, on transport errors only. Never retry until it passes.
- Unknown tier or enum value: T2.
- Any changed file the policy doesn't enumerate: T2. (Approvals' "files no rule covers" and policy-bot's missing policy show how fail-open creeps in.)
- A classification binds to a head SHA. A push, force-push or base change discards it. policy-bot's `invalidate_on_push` is off by default; Depot should always invalidate.
- Stale decision: reclassify past a max age (Approvals `max_age`).
- Kill switch: one flag forces everything to T2 (RADAR §2.6). A daily cap on auto-merges (RADAR runbook caps) bounds the damage of a bad classifier.
- The escalation carries a reason code so Jeff sees why.
- If Depot's own gate or Bar config is unreadable, nothing auto-merges. Never fall through to GitHub's default.

### 3.5 Anti-gaming

The reviewer reads artifacts written by the agent whose work it grades, so treat the diff, commit messages and PR body as untrusted input.

1. **The playbook and schema live in Depot, not in the target repo.** Approvals runs classifiers from the default branch; PR-Agent keeps auto-approval host-only. A PR can never edit its own judge. Add Bar config and playbook paths to protected paths.
2. **Rules the agent cannot argue with.** Hard T2 on tests, CI, lockfiles and steering files, with no LLM involved (Approvals: "ask for a person in a rule that reads no classifier"). GitInject's hardest residual was config-file steering.
3. **Give the reviewer the Ticket (fetched from GitHub) and the raw diff, not what the implementer wrote about it.** No PR body, commit messages or self-assessment. GitInject found PR-body injection weaker than config-file injection but not zero, and SWE-PRBench suggests extra prose context lowers review quality.
4. **The reviewer is a separate session with a separate identity and read-only tools.** It cannot push, label or merge; only Depot's host code does. Approvals' classifier sessions are read-only, with writes carried out afterwards.
5. **Prefer a different model family from the implementer.** From the committee recommendation in [2504.18333](https://arxiv.org/pdf/2504.18333); weak evidence.
6. **Detect, don't only forbid, test gaming.** ImpossibleBench's cheats are the checklist: modified tests (already T2), special-cased expected values, comparison-operator overloading, extra recorded state. Add to the playbook: flag literals that mirror test expectations, `__eq__` or comparison overrides, and module state touched only under test. LLM monitors miss many (42-65% on SWE-bench-style tasks), so lean on the deterministic rules and the size cap.
7. **Sample-audit T1.** Send a fraction of would-be T1 to Jeff anyway to estimate what the classifier misses (3.6).

### 3.6 Measure and tune

- **Observe before enforce.** Run the Bar in shadow mode: record the tier it would pick, auto-merge nothing at T1, and Jeff reviews as normal. Turn T1 on once its picks match Jeff's decisions (Approvals' own rollout: observe until the check titles match reviewers). T0 is unaffected.
- **Record per PR:** tier, reason codes, playbook version, model ID, and the outcome (merged unchanged, changes requested, closed, later reverted or fixed forward).
- **Track two error rates**, which cost different things:
  - Escape rate: T1 or would-be-T1 PRs that Jeff would have changed, or that were reverted or hot-fixed. This is the dangerous one. Depot already counts reverts from day one.
  - Over-escalation rate: T2 PRs Jeff merges unchanged within minutes. This costs only Jeff's time and is the dial to relax.
- **Baseline.** RADAR compared revert rate against non-RADAR diffs and disclosed that this is observational. Compare against Depot's own T2 stream, with the same caveat.
- **Ground truth is sparse.** Reverts are rare, so also use the audit sample and score the classifier against Jeff's verdicts. At a few PRs a day, expect weeks before a handful of escapes appear, which fits the map's "about two weeks of revert data."
- **Dials, cheapest first:** playbook wording and enum definitions, size caps, risk-flag list, daily auto-merge cap, model. Change one at a time and re-score recent history after each change. A named model family upgrades itself (Approvals docs), so pin an exact model ID and treat a model change as a playbook change.
- **Ramp, don't leap.** RADAR relaxed p25 to p50 in steps and gave extra room only to clean-history sources. Start Depot tight (for example 100 lines, 3 files) and loosen per repo after clean data.
- **Fixture corpus.** Keep known-bad PRs (reverted, gamed-test, scope-creep) that the classifier must send to T2, and run them on every playbook or model change. Planted ImpossibleBench-style cheats are cheap to generate.

### 3.7 One agent, or reviewer plus router?

**Recommendation: one LLM call (reviewer-classifier) plus two deterministic layers, not two agents.**

- Evidence: RADAR uses one shared review engine inside a funnel whose other layers are deterministic or ML. Approvals uses narrow classifiers feeding a rule engine, so the "router" is code. No source found puts an LLM router on top of an LLM reviewer.
- Reasons (inference): a second LLM stage adds a second prompt-injection surface and a second error rate to measure, and a router would mostly restate the reviewer's output. Mapping enums to a tier is trivially code.
- When to split later: if shadow data shows one prompt trades off two jobs (finding bugs vs judging scope), split into narrow classifiers as Approvals does (for example `ticket_match` and `diff_risk`), still combined by code, taking the stricter result. A second, different-family model is worth using only on the audit sample.
- Per the map ("an LLM review can block a PR but never approve one"), any separate review skill's output may add T2 reasons and never remove them.

## 4. Open questions for the spec

- Exact size and file caps, and whether they differ per repo (tune in shadow mode).
- Audit-sample size and Jeff's time cost. Starting point: 20% of would-be T1 for the first two weeks, then 5%.
- Whether the reviewer shares Claude Max capacity with implementers (see #5).
- Whether T1 waits a short delay before auto-merge, as RADAR does, so Jeff can veto with `needs-jeff`. Starting point: yes, about 10 minutes.

## 5. What was and wasn't read

- Read in full via fetch: Approvals policy, classifiers, GitHub-rules and setup pages; policy-bot README; RADAR HTML (extracted by a summarizing fetch, not verbatim); Software Engineering at Google ch. 9 (extracted).
- Partial: SWE-PRBench (abstract page only); ImpossibleBench (first 100K of 113K characters); GitInject (first 100K of 178K); Google case study (abstract only).
- Search snippets only, not fetched: Meta DRS blog, arXiv 2504.18333, 2606.13175.
- PR-Agent: docs and config read via the GitHub API with grep; options named above were seen, behavior of each was not tested.
- Fetches were summarized by a small model, so exact figures are worth re-checking at the source before they go into a spec.
