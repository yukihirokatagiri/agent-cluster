import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest

from agentcluster.github_review import prepare_github_review
from agentcluster.protocol.v1 import DiffReviewInput, ReviewRequest
from agentcluster.review_worker import main


def test_github_review_pins_revision_and_deduplicates() -> None:
    repo = "owner/sandbox"
    url = f"https://github.com/{repo}/pull/17"
    base, merge_base = "a" * 40, "b" * 40
    head = "c" * 40

    def api(endpoint: str, *options: str) -> str:
        root = f"repos/{repo}"
        match endpoint.removeprefix(root):
            case "/pulls/17":
                return json.dumps(
                    {"state": "open", "base": base, "head": head, "head_repo": repo}
                )
            case suffix if suffix == f"/compare/{base}...{head}?per_page=1":
                return merge_base + "\n"
            case suffix if suffix == f"/compare/{base}...{head}":
                assert options == ("-H", "Accept: application/vnd.github.diff")
                return "diff --git a/sample.py b/sample.py\n"
            case suffix if suffix == f"/contents/acceptance.txt?ref={merge_base}":
                return "AC1\n"
            case suffix if suffix == f"/contents/api-contract.txt?ref={merge_base}":
                return "HTTP 410\n"
            case _:
                raise AssertionError(endpoint)

    with patch("agentcluster.github_review.github_api", side_effect=api):
        job_id, request = prepare_github_review(url, repo, "low")
        assert (job_id, request) == prepare_github_review(
            "https://github.com/OWNER/SANDBOX/pull/17/",
            repo,
            "low",
        )
        assert prepare_github_review(url, repo, "high")[0] != job_id
        head = "d" * 40
        assert prepare_github_review(url, repo, "low")[0] != job_id
    source = DiffReviewInput.model_validate_json(request.source)
    assert source.base_commit == merge_base and source.head_commit == "c" * 40
    assert source.acceptance_criteria == "AC1" and source.api_contract == "HTTP 410\n"
    assert request.structured is True


def test_github_review_refuses_other_repositories_before_fetching() -> None:
    with patch("agentcluster.github_review.github_api") as api:
        with pytest.raises(ValueError, match="not approved"):
            prepare_github_review(
                "https://github.com/other/sandbox/pull/17", "owner/sandbox", "low"
            )
        api.assert_not_called()


def test_github_review_refuses_forks_before_reading_the_diff() -> None:
    with patch(
        "agentcluster.github_review.github_api",
        return_value='{"state":"open","head_repo":"other/sandbox"}',
    ) as api:
        with pytest.raises(ValueError, match="approved repository"):
            prepare_github_review(
                "https://github.com/owner/sandbox/pull/17", "owner/sandbox", "low"
            )
        assert api.call_count == 1


def test_submit_github_cli_sends_prepared_job(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    url = "https://github.com/owner/sandbox/pull/17"
    job_id = uuid4()
    inputs = DiffReviewInput(
        base_commit="a" * 40,
        head_commit="b" * 40,
        acceptance_criteria="AC1",
        api_contract="",
        diff="diff --git a/sample.py b/sample.py",
    )
    review = ReviewRequest(
        protocol_version="1",
        source=inputs.model_dump_json(),
        structured=True,
        effort="low",
    )

    def submit(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT" and request.url.path == f"/v1/reviews/{job_id}"
        assert ReviewRequest.model_validate_json(request.content) == review
        return httpx.Response(204)

    config = tmp_path / "operator.json"
    config.write_text(
        '{"url":"https://controller.test","ca_file":"/unused","token":"fixture"}'
    )
    args = [
        "agentcluster-review-worker",
        "--config",
        str(config),
        "submit-github",
        url,
        "--allow-repo",
        "owner/sandbox",
    ]
    client = httpx.Client(
        base_url="https://controller.test", transport=httpx.MockTransport(submit)
    )
    with (
        patch("sys.argv", args),
        patch("agentcluster.review_worker.ClientConfig.connect", return_value=client),
        patch(
            "agentcluster.review_worker.prepare_github_review",
            return_value=(job_id, review),
        ) as prepare,
    ):
        main()
    prepare.assert_called_once_with(url, "owner/sandbox", "low")
    assert capsys.readouterr().out.strip() == str(job_id)
