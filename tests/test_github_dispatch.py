"""GitHubForge's dispatch encoding, against a scripted in-memory GitHub.

The live behaviour is the contract suite's (`just contract`). These pin the rules the
adapter itself owns: how a Ticket's state reads from labels, which claim comment wins,
and that an old attempt's claim never blocks a retry.
"""

import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from depot.config import Credentials
from depot.forge.base import (
    AlreadyClaimedError,
    Claim,
    ForgeError,
    PullRequestRef,
    TicketState,
    Tier,
)
from depot.forge.github import GitHubForge, parse_git_diff

REPO = "jeffrichley/proving"


class FakeIssues:
    """Issues, comments, labels and pulls for one repo, keyed like the REST API."""

    def __init__(self) -> None:
        self.labels: list[str] = []
        self.comments: list[dict[str, Any]] = []
        self.pulls: list[dict[str, Any]] = []
        self.escalated: list[dict[str, Any]] = []
        self.before_claim_read: Callable[[], None] | None = None
        # Labels that exist on the repo; adding an unknown one makes GitHub create it.
        self.repo_labels: set[str] = set()
        # A rival's creation of a new label lands just before ours: ours gets a 422.
        self.race_on_new_labels = False
        self.refuse_labels = False
        self.parent: dict[str, Any] | None = None
        self._next_id = 100

    def add_comment(self, body: str) -> dict[str, Any]:
        self._next_id += 1
        comment = {"id": self._next_id, "body": body}
        self.comments.append(comment)
        return comment

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911 - a request router
        path, method = request.url.path, request.method
        if path.endswith("/installation"):
            return httpx.Response(200, json={"id": 7})
        if path == "/app/installations/7/access_tokens":
            body = json.loads(request.content)
            return httpx.Response(
                201,
                json={
                    "token": "ghs_x",
                    "expires_at": "2026-12-03T13:00:00+00:00",
                    "permissions": {},
                    "repositories": [{"name": n} for n in body["repositories"]],
                },
            )
        if path == f"/repos/{REPO}/issues" and method == "GET":
            if b"needs-jeff" in request.url.query:
                return httpx.Response(200, json=self.escalated)
            running = "depot:running" in self.labels
            return httpx.Response(200, json=[{"number": 5}] if running else [])
        if path == f"/repos/{REPO}/issues/5" and method == "GET":
            return httpx.Response(
                200,
                json={
                    "title": "T",
                    "body": "B",
                    "labels": [{"name": n} for n in self.labels],
                },
            )
        if path == f"/repos/{REPO}/issues/5/parent" and method == "GET":
            if self.parent is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=self.parent)
        if path == f"/repos/{REPO}/issues/5/comments" and method == "GET":
            return httpx.Response(200, json=self.comments)
        if path == f"/repos/{REPO}/issues/5/comments" and method == "POST":
            comment = self.add_comment(json.loads(request.content)["body"])
            return httpx.Response(201, json=comment)
        if path == f"/repos/{REPO}/labels" and method == "POST":
            name = json.loads(request.content)["name"]
            if name in self.repo_labels:
                return httpx.Response(
                    422,
                    json={"errors": [{"resource": "Label", "code": "already_exists"}]},
                )
            self.repo_labels.add(name)
            return httpx.Response(201, json={"name": name})
        if path == f"/repos/{REPO}/issues/5/labels" and method == "POST":
            added = json.loads(request.content)["labels"]
            fresh = [n for n in added if n not in self.repo_labels]
            if self.refuse_labels or (self.race_on_new_labels and fresh):
                self.repo_labels.update(fresh)
                return httpx.Response(
                    422, json={"errors": [{"resource": "Label", "code": "invalid"}]}
                )
            self.repo_labels.update(added)
            self.labels += [n for n in added if n not in self.labels]  # idempotent
            return httpx.Response(200, json=[])
        if re.fullmatch(rf"/repos/{REPO}/issues/5/labels/.+", path):
            name = path.rsplit("/", 1)[1].replace("%3A", ":")
            self.labels = [n for n in self.labels if n != name]
            return httpx.Response(200, json=[])
        if (
            re.fullmatch(rf"/repos/{REPO}/issues/comments/\d+", path)
            and method == "DELETE"
        ):
            gone = int(path.rsplit("/", 1)[1])
            self.comments = [c for c in self.comments if c["id"] != gone]
            return httpx.Response(204)
        if (
            re.fullmatch(rf"/repos/{REPO}/issues/comments/\d+", path)
            and method == "PATCH"
        ):
            edited = int(path.rsplit("/", 1)[1])
            for comment in self.comments:
                if comment["id"] == edited:
                    comment["body"] = json.loads(request.content)["body"]
            return httpx.Response(200, json={})
        if path == f"/repos/{REPO}/pulls" and method == "GET":
            return httpx.Response(200, json=self.pulls)
        return httpx.Response(500, json={"message": f"unscripted {method} {path}"})


@pytest.fixture(scope="module")
def credentials() -> Credentials:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return Credentials(app_id="123", private_key=pem)


@pytest.fixture
def issues() -> FakeIssues:
    return FakeIssues()


@pytest.fixture
def forge(
    issues: FakeIssues, credentials: Credentials, clock: Callable[[], datetime]
) -> GitHubForge:
    client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(issues.handle),
    )
    return GitHubForge(credentials, clock, client)


def claim(run_id: str = "aaaa1111") -> Claim:
    return Claim(
        host="h",
        run_id=run_id,
        image_tag="t",
        image_id="i",
        claude_code_version="1",
        plugin_version="1",
        body_hash="x",
    )


@pytest.mark.parametrize(
    ("labels", "state"),
    [
        ([], TicketState.UNCLAIMED),
        (["ready-for-agent", "depot:running"], TicketState.RUNNING),
        (["depot:in-review"], TicketState.IN_REVIEW),
        (["depot:running", "depot:needs-jeff"], TicketState.NEEDS_JEFF),
    ],
)
def test_ticket_state_reads_from_depot_labels(
    forge: GitHubForge, issues: FakeIssues, labels: list[str], state: TicketState
) -> None:
    """The Ticket's state is its Depot label, needs-jeff outranking the rest."""
    issues.labels = labels

    assert forge.get_ticket(REPO, 5).state is state


def test_last_comment_id_skips_depots_own_comments(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """A Depot comment never counts as the last comment a person wrote."""
    person = issues.add_comment("please also handle X")
    issues.add_comment("<!-- depot -->\nsomething from Depot")

    assert forge.get_ticket(REPO, 5).last_comment_id == str(person["id"])


def test_a_claim_that_is_oldest_holds_the_ticket(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """With no rival claim comment, claiming leaves the Ticket running."""
    forge.claim_ticket(REPO, 5, claim())

    assert forge.get_ticket(REPO, 5).state is TicketState.RUNNING


def test_a_claim_survives_losing_the_race_to_create_its_label(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """A rival creates `depot:running` first: our 422 is no failure, the claim holds."""
    issues.race_on_new_labels = True

    forge.claim_ticket(REPO, 5, claim())

    assert forge.get_ticket(REPO, 5).state is TicketState.RUNNING


def test_a_label_the_forge_still_refuses_after_the_retry_is_an_error(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """Only a label race is forgiven; a label GitHub keeps refusing raises."""
    issues.refuse_labels = True

    with pytest.raises(ForgeError):
        forge.claim_ticket(REPO, 5, claim())


def test_a_claim_loses_to_an_older_claim_comment_and_withdraws_itself(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """When another host's claim comment is older, ours is refused and removed."""
    original = forge.get_ticket

    def rival_wins_the_race(repo: str, number: int) -> Any:
        ticket = original(repo, number)
        issues.add_comment("<!-- depot -->\n<!-- depot:claim run=bbbb2222 -->\nrival")
        return ticket

    forge.get_ticket = rival_wins_the_race  # type: ignore[method-assign]  # inject a rival claim mid-race

    with pytest.raises(AlreadyClaimedError):
        forge.claim_ticket(REPO, 5, claim())

    assert not any("aaaa1111" in c["body"] for c in issues.comments)


def test_an_ended_attempts_claim_does_not_block_a_retry(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """Escalating then clearing the label lets a new claim win over the old comment."""
    forge.claim_ticket(REPO, 5, claim("aaaa1111"))
    forge.escalate_ticket(REPO, 5, "it broke")
    issues.labels = []  # Jeff removes depot:needs-jeff

    forge.claim_ticket(REPO, 5, claim("cccc3333"))

    assert forge.get_ticket(REPO, 5).state is TicketState.RUNNING


def test_an_open_pr_is_found_by_the_ticket_branch_prefix(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """Only a PR whose head branch is `depot/<n>-*` belongs to the Ticket."""
    issues.pulls = [
        {"number": 1, "html_url": "u1", "head": {"ref": "depot/55-aaaa1111"}},
        {"number": 2, "html_url": "u2", "head": {"ref": "depot/5-bbbb2222"}},
    ]

    found = forge.find_open_pr(REPO, 5)

    assert found is not None
    assert found.number == 2


def test_running_tickets_carry_the_oldest_live_claim(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """The claim read back is the one that holds the Ticket, parsed from its comment."""
    forge.claim_ticket(REPO, 5, claim("aaaa1111"))
    issues.add_comment(
        "<!-- depot -->\n<!-- depot:claim run=bbbb2222 -->\n```json\nnot json\n```"
    )

    [running] = forge.running_tickets(REPO)

    assert (running.number, running.claim.run_id) == (5, "aaaa1111")


def test_a_running_ticket_with_an_unreadable_claim_is_left_out(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """When whose Ticket it is cannot be told, it is not reported as anyone's."""
    issues.labels = ["depot:running"]
    issues.add_comment("<!-- depot -->\n<!-- depot:claim run=bbbb2222 -->\nno json")

    assert forge.running_tickets(REPO) == []


def test_a_running_ticket_is_stamped_with_when_its_claim_was_made(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """Elapsed time for `depot status` comes from the winning claim comment."""
    forge.claim_ticket(REPO, 5, claim("aaaa1111"))
    issues.comments[0]["created_at"] = "2026-12-03T11:00:00+00:00"

    [running] = forge.running_tickets(REPO)

    assert running.since == datetime.fromisoformat("2026-12-03T11:00:00+00:00")


def test_escalations_list_tickets_and_prs(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """Needs-jeff issues and PRs are both Escalations."""
    issues.escalated = [
        {"number": 1, "title": "t", "html_url": "u1", "labels": [{"name": "x"}]},
        {
            "number": 2,
            "title": "p",
            "html_url": "u2",
            "pull_request": {},
            "labels": [],
        },
    ]

    found = forge.escalations(REPO)

    assert [(e.number, e.kind.value) for e in found] == [
        (1, "ticket"),
        (2, "pull_request"),
    ]


PR = PullRequestRef(repo=REPO, number=5)


def test_set_tier_leaves_one_tier_label_and_one_edited_why_comment(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """Re-running the Bar swaps the Tier label and edits the why-comment in place."""
    issues.labels = ["depot:t2", "depot:needs-jeff"]
    issues.add_comment("<!-- depot -->\n<!-- depot:why -->\nfails closed")

    forge.set_tier(PR, Tier.T0, "first")
    forge.set_tier(PR, Tier.T0, "second")

    assert sorted(issues.labels) == ["depot:t0"]
    [why] = [c for c in issues.comments if "depot:why" in c["body"]]
    assert "second" in why["body"]
    assert len(issues.comments) == 1


def test_a_review_t2_is_labelled_and_says_it_waits_without_a_mention(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """T2 for review carries needs-jeff and opens "Waiting for Jeff's review"; no @."""
    forge.set_tier(PR, Tier.T2, "protected")

    assert sorted(issues.labels) == ["depot:needs-jeff", "depot:t2"]
    body = issues.comments[0]["body"]
    assert "@" not in body
    first_line = body.split("<!-- depot:why -->\n")[1].splitlines()[0]
    assert first_line.startswith("Waiting for Jeff's review")


def test_a_held_t1_keeps_its_label_and_waits_for_review_without_a_mention(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """Observe mode: t1 plus needs-jeff, "Waiting for Jeff's review", no @."""
    forge.set_tier(PR, Tier.T1, "held", held=True)

    assert sorted(issues.labels) == ["depot:needs-jeff", "depot:t1"]
    body = issues.comments[0]["body"]
    assert "@" not in body
    first_line = body.split("<!-- depot:why -->\n")[1].splitlines()[0]
    assert first_line.startswith("Waiting for Jeff's review")


def test_an_escalated_t2_mentions_the_owner_once_across_restamps(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """A broken PR @-mentions the owner; stamping again edits that comment in place."""
    forge.set_tier(PR, Tier.T2, "resolver gave up", escalation=True)
    forge.set_tier(PR, Tier.T2, "resolver gave up", escalation=True)

    [why] = issues.comments
    assert why["body"].count(f"@{REPO.split('/')[0]}") == 1
    assert "Waiting for Jeff's review" not in why["body"]


def test_the_claim_is_read_back_from_its_comment_after_the_attempt_ended(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """The Bar reads the claim even once an end comment has closed the attempt."""
    forge.claim_ticket(REPO, 5, claim("bbbb2222"))
    issues.add_comment("<!-- depot -->\n<!-- depot:end -->\nPR opened")

    found = forge.read_claim(REPO, 5)

    assert found is not None
    assert found.run_id == "bbbb2222"


RAW_DIFF = """diff --git a/src/a.py b/src/a.py
index 111..222 100644
--- a/src/a.py
+++ b/src/a.py
@@ -1,2 +1,2 @@
-old
+new  # noqa
 same
diff --git a/old name.md b/new name.md
similarity index 90%
rename from old name.md
rename to new name.md
diff --git a/run.sh b/run.sh
old mode 100644
new mode 100755
diff --git a/link b/link
new file mode 120000
index 0000000..333
--- /dev/null
+++ b/link
@@ -0,0 +1 @@
+target
diff --git a/vendor/lib b/vendor/lib
new file mode 160000
index 0000000..444
diff --git a/pic.png b/pic.png
index 555..666 100644
Binary files a/pic.png and b/pic.png differ
"""


def test_a_raw_git_diff_is_read_into_per_file_facts() -> None:
    """Paths, renames, counts, modes, symlinks, submodules and binaries all come out."""
    by_path = {c.path: c for c in parse_git_diff(RAW_DIFF)}

    assert by_path["src/a.py"].additions == 1
    assert by_path["src/a.py"].deletions == 1
    assert "+new  # noqa" in by_path["src/a.py"].patch
    assert by_path["new name.md"].previous_path == "old name.md"
    assert by_path["run.sh"].mode_changed
    assert by_path["link"].symlink
    assert by_path["vendor/lib"].submodule
    assert by_path["pic.png"].binary
    assert not by_path["src/a.py"].binary
    assert not by_path["src/a.py"].mode_changed


def test_the_ticket_context_has_the_newest_agent_brief_and_the_parent(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """The Assessor reads the newest Agent Brief, skips Depot's comments, and the parent."""
    issues.add_comment("## Agent Brief\nold")
    issues.add_comment("chatter")
    issues.add_comment("## Agent Brief\nnew")
    issues.add_comment("<!-- depot -->\n## Agent Brief\nDepot's own")
    issues.parent = {"title": "Spec", "body": "Parent body"}

    context = forge.read_ticket_context(REPO, 5)

    assert context.brief == "## Agent Brief\nnew"
    assert (context.parent_title, context.parent_body) == ("Spec", "Parent body")
    assert (context.title, context.body) == ("T", "B")


def test_a_ticket_with_no_brief_or_parent_has_neither(
    forge: GitHubForge, issues: FakeIssues
) -> None:
    """No brief comment and a 404 for the parent read as None."""
    context = forge.read_ticket_context(REPO, 5)

    assert context.brief is None
    assert context.parent_title is None
