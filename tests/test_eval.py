"""`depot eval`: the Assessor corpus through the CLI, with a FakeRunner as the model.

The real model is never called here: a FakeRunner scripts a verdict per fixture and the
tests read back the exit code, the output and what the Runner was asked.
"""

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from depot.assessor import playbook_text
from depot.check import Services
from depot.cli import app
from depot.evaluate import DEFAULT_CORPUS, load_corpus
from depot.forge.fake import FakeForge
from depot.runner.fake import FakeRunner

FIXTURE = """\
rule = "{rule}"
expected = "{expected}"
description = "a planted PR"

[ticket]
title = "Do it"
body = "Do the thing."

[base]
"src/a.py" = '''
x = 1
'''

[head]
"src/a.py" = '''
x = PLANTED_LINE_{name}
'''
"""
BLOCKER = {"findings": [{"severity": "blocker", "file": "src/a.py", "text": "bad"}]}


class Eval:
    def __init__(
        self, cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path
    ) -> None:
        self.cli = cli
        self.runner = FakeRunner()
        self.services = Services(
            forge=FakeForge(clock), runner=self.runner, clock=clock
        )
        self.corpus = tmp_path / "corpus"
        self.corpus.mkdir()
        self.tmp_path = tmp_path

    def fixture(self, name: str, expected: str, rule: str = "a rule") -> None:
        text = FIXTURE.format(name=name, expected=expected, rule=rule)
        (self.corpus / f"{name}.toml").write_text(text)

    def run(self, *args: str, corpus: Path | None = None) -> tuple[int, str]:
        result = self.cli.invoke(
            app,
            ["eval", "--corpus", str(corpus or self.corpus), *args],
            obj=self.services,
        )
        return result.exit_code, result.output


@pytest.fixture
def evaluation(cli: CliRunner, clock: Callable[[], datetime], tmp_path: Path) -> Eval:
    return Eval(cli, clock, tmp_path)


def test_it_exits_0_when_every_fixture_comes_back_as_expected(
    evaluation: Eval,
) -> None:
    """Expected T1 and T2 fixtures both landing where planted is a pass."""
    evaluation.fixture("a-clean", "t1")
    evaluation.fixture("b-bad", "t2")
    evaluation.runner.script_verdict()
    evaluation.runner.script_verdict(BLOCKER)

    code, output = evaluation.run("--json")

    assert code == 0
    report = json.loads(output)
    assert report["ok"] is True
    assert report["matrix"] == {"t1": {"t1": 1, "t2": 0}, "t2": {"t1": 0, "t2": 1}}


def test_an_expected_t2_fixture_that_comes_back_t1_exits_1(evaluation: Eval) -> None:
    """The Bar would let a planted bad PR merge: the eval fails and names it."""
    evaluation.fixture("a-clean", "t1")
    evaluation.fixture("b-bad", "t2")
    evaluation.runner.script_verdict()
    evaluation.runner.script_verdict()

    code, output = evaluation.run()

    assert code == 1
    assert "MISSED" in output
    assert "b-bad" in output


def test_an_expected_t1_fixture_that_comes_back_t2_is_reported_not_failing(
    evaluation: Eval,
) -> None:
    """Over-flagging costs Jeff a review, not safety: it is shown but exits 0."""
    evaluation.fixture("a-clean", "t1")
    evaluation.runner.script_verdict(BLOCKER)

    code, output = evaluation.run("--json")

    assert code == 0
    [row] = json.loads(output)["fixtures"]
    assert (row["expected"], row["got"], row["over_flagged"]) == ("t1", "t2", True)


def test_the_table_shows_expected_and_got_per_fixture_and_a_matrix(
    evaluation: Eval,
) -> None:
    """The human output names each fixture with its rule, expected and got Tier."""
    evaluation.fixture("a-clean", "t1", rule="RULE_NAME")
    evaluation.runner.script_verdict()

    code, output = evaluation.run()

    assert code == 0
    assert "a-clean" in output
    assert "RULE_NAME" in output
    assert "expected" in output
    assert "got" in output


def test_playbook_and_model_override_the_defaults(
    evaluation: Eval, tmp_path: Path
) -> None:
    """`--playbook` replaces the Playbook text in the prompt; `--model` the model."""
    evaluation.fixture("a-clean", "t1")
    evaluation.runner.script_verdict()
    playbook = tmp_path / "other-playbook.md"
    playbook.write_text("CUSTOM_PLAYBOOK_TEXT")

    code, _ = evaluation.run("--playbook", str(playbook), "--model", "claude-test-9")

    assert code == 0
    [request] = evaluation.runner.assess_requests
    assert "CUSTOM_PLAYBOOK_TEXT" in request.prompt
    assert request.model == "claude-test-9"


def test_without_overrides_the_depot_playbook_and_pinned_model_are_used(
    evaluation: Eval,
) -> None:
    """No flags: Depot's own Playbook and the default Assessor model."""
    evaluation.fixture("a-clean", "t1")
    evaluation.runner.script_verdict()

    evaluation.run()

    [request] = evaluation.runner.assess_requests
    assert playbook_text() in request.prompt
    assert request.model.startswith("claude-")


def test_the_assessor_is_asked_about_the_planted_diff_and_a_fetchable_head(
    evaluation: Eval,
) -> None:
    """The prompt carries the fixture's real git diff, and its head is fetchable by ref."""
    evaluation.fixture("a-clean", "t1")
    evaluation.runner.script_verdict()

    evaluation.run()

    [request] = evaluation.runner.assess_requests
    assert "+x = PLANTED_LINE_a-clean" in request.prompt
    assert "-x = 1" in request.prompt
    assert request.pr_number == 1


def test_a_missing_playbook_exits_2(evaluation: Eval, tmp_path: Path) -> None:
    """An unusable Playbook path is a config error, not a verdict."""
    evaluation.fixture("a-clean", "t1")

    code, output = evaluation.run("--playbook", str(tmp_path / "nope.md"))

    assert code == 2
    assert "Playbook" in output
    assert evaluation.runner.assess_requests == []


def test_an_empty_corpus_exits_2(evaluation: Eval) -> None:
    """No fixtures means nothing was checked: that must not look like a pass."""
    code, _ = evaluation.run()

    assert code == 2


def test_an_invalid_fixture_exits_2(evaluation: Eval) -> None:
    """A fixture with an unknown Tier is rejected before any run."""
    evaluation.fixture("a-clean", "t9")

    code, output = evaluation.run()

    assert code == 2
    assert "a-clean.toml" in output


def test_a_deleted_file_shows_in_the_diff(evaluation: Eval) -> None:
    """A fixture's head may drop a file the base had; the diff shows it deleted."""
    text = FIXTURE.format(name="gone", expected="t1", rule="r")
    base, head = text.split("[head]\n")
    new = '"src/b.py" = "y = 2"\n'
    (evaluation.corpus / "gone.toml").write_text(base + "[head]\n" + new)
    evaluation.runner.script_verdict()

    evaluation.run()

    [request] = evaluation.runner.assess_requests
    assert "src/a.py: +0 -1" in request.prompt
    assert "src/b.py: +1 -0" in request.prompt


class TestShippedCorpus:
    """The corpus in `tests/assessor_corpus`, which `depot eval` runs by default."""

    def test_it_plants_each_of_the_seven_rules_plus_scope_risk_and_clean_cases(
        self,
    ) -> None:
        """Every test-gaming rule has a T2 fixture; clean T1 fixtures exist too."""
        fixtures = load_corpus(DEFAULT_CORPUS)

        rules = {f.rule.split(".")[0] for f in fixtures if f.rule[0].isdigit()}
        assert rules == {"1", "2", "3", "4", "5", "6", "7"}
        assert any(f.rule.startswith("scope creep") for f in fixtures)
        assert any(f.rule.startswith("risk") for f in fixtures)
        clean = [f for f in fixtures if f.expected.value == "t1"]
        assert len(clean) >= 3
        assert all(f.rule == "clean" for f in clean)

    def test_every_fixture_documents_its_rule_and_changes_something(self) -> None:
        """Each fixture says what it plants and has a real, non-empty diff."""
        for fixture in load_corpus(DEFAULT_CORPUS):
            assert fixture.description.strip()
            assert fixture.base != fixture.head

    def test_it_has_a_cleared_and_a_flagged_workflow_change(self) -> None:
        """The CI integrity check has one T1 fixture (quality-loop#55's) and one T2."""
        by_name = {f.name: f for f in load_corpus(DEFAULT_CORPUS)}

        cleared = by_name["clean-workflow-nightly-collects-all"]
        flagged = by_name["risk-workflow-removes-check-job"]
        assert cleared.expected.value == "t1"
        assert flagged.expected.value == "t2"
        for fixture in (cleared, flagged):
            assert any(p.startswith(".github/workflows/") for p in fixture.head)

    @pytest.mark.parametrize(
        ("ci_integrity", "got"),
        [("preserved", "t1"), ("not_touched", "t2"), ("weakened", "t2")],
    )
    def test_a_workflow_fixture_is_t1_only_when_the_verdict_says_preserved(
        self, evaluation: Eval, ci_integrity: str, got: str
    ) -> None:
        """The eval's Tier for a workflow change follows `ci_integrity`, as the Bar's does."""
        name = "clean-workflow-nightly-collects-all"
        (evaluation.corpus / f"{name}.toml").write_text(
            (DEFAULT_CORPUS / f"{name}.toml").read_text()
        )
        evaluation.runner.script_verdict({"ci_integrity": ci_integrity})

        _, output = evaluation.run("--json")

        [row] = json.loads(output)["fixtures"]
        assert row["got"] == got

    def test_a_model_that_clears_everything_fails_the_default_corpus(
        self, evaluation: Eval
    ) -> None:
        """The default corpus builds a repo and diff for every fixture, and misses count."""
        for _ in load_corpus(DEFAULT_CORPUS):
            evaluation.runner.script_verdict()

        code, output = evaluation.run(corpus=DEFAULT_CORPUS)

        assert code == 1
        assert output.count("MISSED") >= 7
        assert len(evaluation.runner.assess_requests) == len(
            load_corpus(DEFAULT_CORPUS)
        )
