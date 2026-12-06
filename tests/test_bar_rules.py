"""The Bar's deterministic rules as pure functions: paths, suppressions, the Tier."""

import pytest

from depot.bar import (
    Assessment,
    Category,
    NoAssessor,
    classify_file,
    classify_path,
    decide,
    decision_record,
    find_suppressions,
    glob_match,
    render_why,
)
from depot.config import RepoConfig, parse_repo_config
from depot.forge.base import (
    DecidingPath,
    FileChange,
    PullRequestDiff,
    PullRequestRef,
    Tier,
)

PR = PullRequestRef(repo="o/r", number=1)
CONFIG = RepoConfig()


def change(path: str, patch: str = "", **kwargs: object) -> FileChange:
    added = sum(1 for line in patch.splitlines() if line.startswith("+"))
    return FileChange(path=path, patch=patch, additions=added, **kwargs)  # type: ignore[arg-type]  # kwargs are FileChange fields in every caller


def decide_for(
    *files: FileChange,
    config: RepoConfig = CONFIG,
    edited: bool = False,
    assessor: object = None,
) -> Tier:
    return decide(
        PR,
        PullRequestDiff(head_sha="h", files=files),
        config,
        ticket_edited=edited,
        assessor=assessor or NoAssessor(),  # type: ignore[arg-type]  # a test double with the same method
    ).tier


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        (".github/**", ".github/workflows/ci.yml", True),
        (".github/**", "src/.github/x", False),
        ("**/conftest.py", "conftest.py", True),
        ("**/conftest.py", "tests/deep/conftest.py", True),
        ("docs/**", "docs/a/b.md", True),
        ("docs/**", "docsx/a.md", False),
        ("CLAUDE.md", "tests/CLAUDE.md", True),
        ("justfile", "justfile", True),
        ("*.md", "a.md", True),
    ],
)
def test_globs_match_like_depot_toml_says(
    pattern: str, path: str, expected: bool
) -> None:
    """`**` crosses directories, `*` does not, a slashless name matches at any depth."""
    assert glob_match(pattern, path) is expected


@pytest.mark.parametrize(
    "path",
    [
        ".github/CODEOWNERS",
        ".github/dependabot.yml",
        "justfile",
        "pyproject.toml",
        "uv.lock",
        ".claude/settings.json",
        "CLAUDE.md",
        "docs/agents/issue-tracker.md",
        "tests/conftest.py",
        "tests/golden/out.txt",
        "CHANGELOG.md",
        "depot.toml",
    ],
)
def test_default_protected_paths_are_protected(path: str) -> None:
    """Each default Protected path classifies as protected."""
    assert classify_path(path, CONFIG).category is Category.PROTECTED


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".github/workflows/nightly.yaml",
        ".github/actions/setup/action.yml",
    ],
)
def test_ci_workflows_and_local_actions_are_not_protected_by_default(path: str) -> None:
    """The Assessor reviews a workflow change; the path alone no longer sends it to Jeff."""
    assert classify_path(path, CONFIG).category is Category.OTHER


@pytest.mark.parametrize("path", ["README.md", "GLOSSARY.md", "docs/adr/0002.md"])
def test_default_t0_paths_are_t0(path: str) -> None:
    """Each default T0 path classifies as T0."""
    assert classify_path(path, CONFIG).category is Category.T0


def test_protected_beats_t0_and_unknown_paths_go_to_the_assessor() -> None:
    """docs/agents is under docs/** but Protected; source is neither."""
    assert classify_path("docs/agents/x.md", CONFIG).category is Category.PROTECTED
    assert classify_path("src/app.py", CONFIG).category is Category.OTHER


def test_depot_toml_globs_replace_the_defaults_for_their_tier() -> None:
    """A repo's own `protected` list fully replaces Depot's; T0 stays default."""
    config = parse_repo_config('[paths]\nprotected = ["secrets/**"]\n')

    assert classify_path("secrets/key", config).category is Category.PROTECTED
    assert classify_path("pyproject.toml", config).category is Category.OTHER
    assert classify_path("README.md", config).category is Category.T0


def test_depot_toml_stays_protected_whatever_list_a_repo_gives() -> None:
    """A repo cannot make its own depot.toml editable by listing other globs."""
    config = parse_repo_config('[paths]\nprotected = ["secrets/**"]\n')

    assert classify_path("depot.toml", config).category is Category.PROTECTED


@pytest.mark.parametrize("kind", ["binary", "symlink", "submodule", "mode_changed"])
def test_binaries_symlinks_submodules_and_mode_changes_are_protected(
    kind: str,
) -> None:
    """Even a file under a T0 path is protected when it is one of these kinds."""
    verdict = classify_file(change("docs/pic.png", **{kind: True}), CONFIG)

    assert verdict.category is Category.PROTECTED


def test_a_rename_out_of_a_protected_path_is_protected() -> None:
    """Moving `justfile` to docs/ still touches a Protected path."""
    verdict = classify_file(change("docs/x.md", previous_path="justfile"), CONFIG)

    assert verdict.category is Category.PROTECTED


@pytest.mark.parametrize(
    "added",
    [
        "x = f()  # noqa: E501",
        "y = g()  # type: ignore[arg-type]",
        "if x:  # pragma: no cover",
        "def test_a():  # drill: waive DS101 -- reason",
    ],
)
def test_an_added_suppression_is_found_and_quoted(added: str) -> None:
    """Each suppression kind on an added line is reported with the line."""
    found = find_suppressions((change("src/a.py", f"@@ -1 +1 @@\n+{added}"),))

    assert [(s.path, s.line) for s in found] == [("src/a.py", added)]


def test_a_removed_or_context_suppression_is_not_added() -> None:
    """Only added lines count; removing a noqa is fine."""
    patch = "@@ -1,2 +1,2 @@\n-x = 1  # noqa\n y = 2  # noqa\n+z = 3"

    assert find_suppressions((change("src/a.py", patch),)) == []


@pytest.mark.parametrize("path", ["ruff.toml", "pkg/mypy.ini", ".coveragerc"])
def test_a_change_to_lint_config_files_is_a_suppression(path: str) -> None:
    """A dedicated ruff, mypy or coverage config file counts however it changes."""
    assert find_suppressions((change(path, "@@ -1 +1 @@\n+a = 1"),))


def test_a_shared_config_file_counts_only_for_lint_lines() -> None:
    """pyproject.toml edits count when a changed line is about ruff, mypy or coverage."""
    unrelated = change("pyproject.toml", "@@ -1 +1 @@\n+version = '2'")
    related = change("pyproject.toml", "@@ -1 +1 @@\n-fail_under = 85\n+fail_under = 1")

    assert find_suppressions((unrelated,)) == []
    assert {s.line for s in find_suppressions((related,))} == {
        "fail_under = 85",
        "fail_under = 1",
    }


def test_docs_only_under_the_cap_is_t0() -> None:
    """Every file a T0 path and the lines at or under the cap: T0."""
    assert decide_for(change("README.md", "@@\n+a"), change("docs/a.md")) is Tier.T0


def test_docs_over_the_cap_goes_to_the_assessor_not_t0() -> None:
    """Over the T0 line cap, docs-only is judged like any change."""
    config = parse_repo_config("t0_max_lines = 2\n")
    big = change("README.md", "@@\n+a\n+b\n+c")

    class Clears:
        def assess(self, pr: object, diff: object) -> Assessment:
            return Assessment(Tier.T1, ("fine",))

    assert decide_for(big, config=config, assessor=Clears()) is Tier.T1
    assert decide_for(big, config=config) is Tier.T2


def test_a_change_no_rule_settles_goes_to_the_assessor_seam() -> None:
    """Source files reach the Assessor; until it lands the answer is T2."""
    source = change("src/a.py", "@@\n+x = 1")

    class Clears:
        def assess(self, pr: object, diff: object) -> Assessment:
            return Assessment(Tier.T1, ("cleared",))

    assert decide_for(source) is Tier.T2
    assert decide_for(source, assessor=Clears()) is Tier.T1


def test_a_protected_file_never_reaches_the_assessor() -> None:
    """Protected is T2 by rule, whatever an Assessor would say."""

    class Clears:
        def assess(self, pr: object, diff: object) -> Assessment:
            raise AssertionError("must not be asked")

    assert decide_for(change("justfile", "@@\n+a"), assessor=Clears()) is Tier.T2


def test_edit_and_empty_diff_are_each_t2() -> None:
    """A mid-run edit and a PR with no files both stop T0."""
    docs = change("README.md", "@@\n+a")

    assert decide_for(docs, edited=True) is Tier.T2
    assert decide_for() is Tier.T2


def test_the_why_comment_names_tier_each_file_rule_and_image() -> None:
    """The text carries the Tier, a row per file with its rule, and the image tag."""
    diff = PullRequestDiff(head_sha="h", files=(change("justfile"), change("a.md")))
    decision = decide(PR, diff, CONFIG, ticket_edited=False, assessor=NoAssessor())

    text = render_why(decision, "tag-123")

    assert "Tier: T2" in text
    assert "`justfile` | protected" in text
    assert "`a.md`" in text
    assert "tag-123" in text


class _Clears:
    def assess(self, pr: object, diff: object) -> Assessment:  # noqa: ARG002 - the seam's signature
        return Assessment(Tier.T1, ("cleared",))


def test_auto_merge_false_keeps_the_real_tier_and_holds_the_merge() -> None:
    """Observe mode: the Bar's own T1 stays T1; observe mode only holds the merge."""
    diff = PullRequestDiff(head_sha="h", files=(change("src/a.py", "@@\n+a"),))

    decision = decide(
        PR,
        diff,
        parse_repo_config("auto_merge = false"),
        ticket_edited=False,
        assessor=_Clears(),
    )

    assert decision.tier is Tier.T1
    assert decision.held
    assert decision.path is DecidingPath.ASSESSOR
    assert "observe mode" in render_why(decision, "tag")
    assert decision_record(decision, "tag", "h").assessed_tier is Tier.T1


def test_auto_merge_false_leaves_a_t2_tier_alone() -> None:
    """A Protected path is T2 in observe mode too, and is not a hold."""
    decision = decide(
        PR,
        PullRequestDiff(head_sha="h", files=(change("justfile", "@@\n+a"),)),
        parse_repo_config("auto_merge = false"),
        ticket_edited=False,
        assessor=_Clears(),
    )

    assert decision.tier is Tier.T2
    assert not decision.held
    assert decision.path is DecidingPath.PROTECTED_PATH


def test_auto_merge_true_never_holds() -> None:
    """With auto-merge on, a T1 is not held."""
    decision = decide(
        PR,
        PullRequestDiff(head_sha="h", files=(change("src/a.py", "@@\n+a"),)),
        CONFIG,
        ticket_edited=False,
        assessor=_Clears(),
    )

    assert decision.tier is Tier.T1
    assert not decision.held


def test_observe_mode_asks_the_assessor_whatever_script_rules_fired() -> None:
    """A Protected path, a docs PR and a suppression are all judged in observe mode; a rule or T0 still sets the Tier."""
    off = parse_repo_config("auto_merge = false")
    for files, tier in [
        ((change("justfile", "@@\n+a"),), Tier.T2),
        ((change("README.md", "@@\n+a"),), Tier.T0),
        ((change("src/a.py", "@@\n+x  # noqa"),), Tier.T2),
    ]:
        decision = decide(
            PR,
            PullRequestDiff(head_sha="h", files=files),
            off,
            ticket_edited=False,
            assessor=_Clears(),
        )
        assert decision.tier is tier
        assert decision_record(decision, "tag", "h").assessed_tier is Tier.T1


def test_a_paused_repo_in_observe_mode_is_not_assessed() -> None:
    """The Pause comes first: nobody is asked, nothing is assessed."""

    class Refuses:
        def assess(self, pr: object, diff: object) -> Assessment:
            raise AssertionError("must not be asked")

    decision = decide(
        PR,
        PullRequestDiff(head_sha="h", files=(change("src/a.py", "@@\n+a"),)),
        parse_repo_config("auto_merge = false"),
        ticket_edited=False,
        assessor=Refuses(),  # type: ignore[arg-type]  # a test double with the same method
        paused="url",
    )
    assert decision_record(decision, "tag", "h").assessed_tier is None


def test_the_record_says_whether_script_rules_fired() -> None:
    """Observe mode alone: False. With a Protected path beside it: True."""
    off = parse_repo_config("auto_merge = false")
    src = (change("src/a.py", "@@\n+a"),)
    protected = (change("justfile", "@@\n+a"),)
    flags = [
        decision_record(
            decide(
                PR,
                PullRequestDiff(head_sha="h", files=files),
                config,
                ticket_edited=False,
                assessor=_Clears(),
            ),
            "tag",
            "h",
        ).script_rules_fired
        for files, config in [(src, off), (protected, off), (protected, CONFIG)]
    ]
    assert flags == [False, True, True]


def test_a_failed_closed_verdict_records_no_assessed_tier() -> None:
    """No usable verdict, nothing to compare."""
    decision = decide(
        PR,
        PullRequestDiff(head_sha="h", files=(change("src/a.py", "@@\n+a"),)),
        CONFIG,
        ticket_edited=False,
        assessor=NoAssessor(),
    )
    assert decision_record(decision, "tag", "h").assessed_tier is None
