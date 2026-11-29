import subprocess
from pathlib import Path

import httpx
import pytest

from agentcluster.ado_issue import prepare_ado_issue
from agentcluster.protocol.v1 import DiffReviewInput


def test_ado_work_item_uses_the_approved_pr_and_pinned_git_diff(tmp_path: Path) -> None:
    git = [
        "git",
        "-C",
        str(tmp_path),
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.test",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run(git + ["init", "-q"], check=True)
    (tmp_path / "acceptance.txt").write_text(
        "AC1: Review the sample\n", encoding="utf-8"
    )
    (tmp_path / "api-contract.txt").write_text("HTTP 410\n", encoding="utf-8")
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-qm", "criteria"], check=True)
    (tmp_path / "sample.py").write_text("sample = 42\n", encoding="utf-8")
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-qm", "source"], check=True)
    base, head = subprocess.check_output(
        git + ["rev-parse", "HEAD^", "HEAD"], text=True
    ).splitlines()
    project = "org/Test Project"
    url = "https://dev.azure.com/org/Test%20Project/_workitems/edit/5"
    pr = "https://dev.azure.com/org/Test%20Project/_git/sandbox/pullrequest/7"
    description = f"<ul><li>PR: <code>{pr}</code></li><li>Head commit: <code>{head}</code></li><li>Jobs: <code>pr-diff-review, workspace-checks-online</code></li></ul>"
    source_head = head

    def server(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.host == "dev.azure.com"
        assert request.url.params["api-version"] == "7.1"
        if request.url.path == "/org/Test Project/_apis/wit/workitems/5":
            assert request.url.params["fields"] == "System.Description"
            return httpx.Response(
                200, json={"fields": {"System.Description": description}}
            )
        assert (
            request.url.path
            == "/org/Test Project/_apis/git/repositories/sandbox/pullrequests/7"
        )
        return httpx.Response(
            200,
            json={
                "status": "active",
                "repository": {"name": "sandbox"},
                "lastMergeSourceCommit": {"commitId": source_head},
                "lastMergeTargetCommit": {"commitId": base},
            },
        )

    with httpx.Client(
        base_url="https://dev.azure.com", transport=httpx.MockTransport(server)
    ) as client:
        result = prepare_ado_issue(client, url, project, "sandbox", tmp_path, "low")
        assert result == prepare_ado_issue(
            client, url + "/", project, "sandbox", tmp_path, "low"
        )
        request = result[1]
        diff = DiffReviewInput.model_validate_json(request.review.source)
        assert diff.base_commit == base and diff.head_commit == head
        assert "+sample = 42" in diff.diff and diff.api_contract.strip() == "HTTP 410"
        assert (
            str(request.origin.issue_url) == url
            and str(request.origin.pull_request_url) == pr
        )
        source_head = "f" * 40
        with pytest.raises(ValueError, match="PR head changed"):
            prepare_ado_issue(client, url, project, "sandbox", tmp_path, "low")


def test_ado_rejects_an_unapproved_project_before_using_credentials(
    tmp_path: Path,
) -> None:
    def server(_: httpx.Request) -> httpx.Response:
        raise AssertionError("expected no Azure DevOps calls")

    with httpx.Client(
        base_url="https://dev.azure.com", transport=httpx.MockTransport(server)
    ) as client:
        with pytest.raises(ValueError, match="project is not approved"):
            prepare_ado_issue(
                client,
                "https://dev.azure.com/other/Test/_workitems/edit/5",
                "org/Test",
                "sandbox",
                tmp_path,
                "low",
            )
