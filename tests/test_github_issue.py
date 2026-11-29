import json
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentcluster.github_issue import prepare_github_issue
from agentcluster.protocol.v1 import DiffReviewInput, ReviewRequest


def test_issue_pins_review_and_creates_a_stable_run_id() -> None:
    repo = "owner/sandbox"
    url = f"https://github.com/{repo}/issues/2"
    pr = f"https://github.com/{repo}/pull/1"
    head = "b" * 40
    body = f"- PR: `{pr}`\n- Head commit: `{head}`\n- Jobs: `pr-diff-review, workspace-checks-online`\n"
    fields = {"state": "open", "is_pr": False, "body": body}
    diff = DiffReviewInput(
        base_commit="a" * 40,
        head_commit=head,
        acceptance_criteria="AC1",
        api_contract="",
        diff="diff --git sample",
    )
    review = ReviewRequest(
        protocol_version="1", source=diff.model_dump_json(), structured=True
    )
    with (
        patch(
            "agentcluster.github_issue.github_api", return_value=json.dumps(fields)
        ) as github,
        patch(
            "agentcluster.github_issue.prepare_github_review",
            return_value=(uuid4(), review),
        ) as prepare,
    ):
        run, request = prepare_github_issue(url, repo, "low")
        assert (run, request) == prepare_github_issue(url + "/", repo, "low")
        assert (
            str(request.origin.issue_url) == url and request.origin.head_commit == head
        )
        prepare.assert_called_with(pr, repo, "low")
        assert all(
            call.args[0] == "repos/owner/sandbox/issues/2"
            for call in github.call_args_list
        )
        github.return_value = json.dumps(
            fields | {"body": body.replace(head, "c" * 40)}
        )
        with pytest.raises(ValueError, match="PR head changed"):
            prepare_github_issue(url, repo, "low")
        prepare.reset_mock()
        github.return_value = json.dumps(
            fields | {"body": body.replace("workspace-checks-online", "run-shell")}
        )
        with pytest.raises(ValueError, match="supported review and workspace jobs"):
            prepare_github_issue(url, repo, "low")
        prepare.assert_not_called()
