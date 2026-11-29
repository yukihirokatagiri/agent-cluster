"""Parse the fixed issue task and build its provider-independent run request."""

import re
from dataclasses import dataclass
from uuid import NAMESPACE_URL, UUID, uuid5

from agentcluster.protocol.v1 import DiffReviewInput, ReviewRequest
from agentcluster.workflow import IssueRunRequest


class IssueTaskError(ValueError):
    pass


@dataclass(frozen=True)
class IssueTask:
    pull_request: str
    head: str


def parse_task(body: str) -> IssueTask:
    fields = re.findall(
        r"^- (PR|Head commit|Jobs): `([^`\r\n]+)`[ \t]*\r?$", body, re.MULTILINE
    )
    spec = dict(fields)
    if len(fields) != 3 or set(spec) != {"PR", "Head commit", "Jobs"}:
        raise IssueTaskError("the task requires one PR, Head commit, and Jobs field")
    jobs = [job.strip() for job in spec["Jobs"].split(",")]
    if len(jobs) != 2 or set(jobs) != {"pr-diff-review", "workspace-checks-online"}:
        raise IssueTaskError(
            "the task requires the supported review and workspace jobs"
        )
    head = spec["Head commit"]
    if not re.fullmatch(r"[a-f0-9]{40}", head):
        raise IssueTaskError("the task must pin a full head commit SHA")
    return IssueTask(spec["PR"], head)


def issue_run(
    issue_url: str, pr_url: str, task: IssueTask, review_id: UUID, review: ReviewRequest
) -> tuple[UUID, IssueRunRequest]:
    if DiffReviewInput.model_validate_json(review.source).head_commit != task.head:
        raise IssueTaskError("the PR head changed since the task was prepared")
    request = IssueRunRequest.model_validate(
        {
            "origin": {
                "issue_url": issue_url,
                "pull_request_url": pr_url,
                "head_commit": task.head,
            },
            "review": review,
        }
    )
    return uuid5(
        NAMESPACE_URL, f"{issue_url}#agentcluster-issue-run-{review_id}"
    ), request
