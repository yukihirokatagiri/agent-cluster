"""Resolve an approved GitHub pull request into an ordinary diff review job."""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from agentcluster.protocol.v1 import DiffReviewInput, ReviewRequest
from agentcluster.review import MAX_INPUT

_GITHUB_URL = re.compile(
    r"https://github\.com/([a-zA-Z0-9-]{1,39}/[a-zA-Z0-9_.-]{1,100})/(pull|issues)/([1-9][0-9]{0,18})/?"
)


class GitHubReviewError(ValueError):
    pass


def github_api(endpoint: str, *options: str) -> str:
    with tempfile.TemporaryFile() as stdout:
        try:
            subprocess.run(
                [
                    "gh",
                    "api",
                    "--hostname",
                    "github.com",
                    "--method",
                    "GET",
                    *options,
                    endpoint,
                ],
                stdout=stdout,
                stderr=subprocess.DEVNULL,
                env=dict(os.environ, GH_PROMPT_DISABLED="1"),
                timeout=30,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitHubReviewError(
                f"could not read {endpoint} using gh ({type(exc).__name__})"
            ) from exc
        stdout.seek(0)
        content = stdout.read(MAX_INPUT + 1)
    if len(content) > MAX_INPUT:
        raise GitHubReviewError("GitHub response exceeds 64 KiB")
    return content.decode()


def prepare_github_review(
    url: str, allowed_repo: str, effort: str
) -> tuple[UUID, ReviewRequest]:
    repo, number = approved_github_url(url, allowed_repo, "pull")
    root = f"repos/{repo}"
    details = json.loads(
        github_api(
            f"{root}/pulls/{number}",
            "--jq",
            "{state, base: .base.sha, head: .head.sha, head_repo: .head.repo.full_name}",
        )
    )
    if (
        not isinstance(details, dict)
        or details.get("state") != "open"
        or str(details.get("head_repo")).lower() != repo
    ):
        raise GitHubReviewError(
            "expected an open pull request from a branch in the approved repository"
        )
    base, head = details.get("base"), details.get("head")
    if not (
        isinstance(base, str)
        and re.fullmatch(r"[a-f0-9]{40}", base)
        and isinstance(head, str)
        and re.fullmatch(r"[a-f0-9]{40}", head)
    ):
        raise GitHubReviewError("GitHub did not provide valid commit IDs")
    comparison = f"{root}/compare/{base}...{head}"
    merge_base = github_api(
        comparison + "?per_page=1", "--jq", ".merge_base_commit.sha"
    ).strip()
    if not re.fullmatch(r"[a-f0-9]{40}", merge_base):
        raise GitHubReviewError("GitHub did not provide a valid merge base")
    diff = github_api(comparison, "-H", "Accept: application/vnd.github.diff")
    if not diff.startswith("diff --git "):
        raise GitHubReviewError("GitHub did not provide a nonempty diff")
    raw = "Accept: application/vnd.github.raw+json"
    inputs = DiffReviewInput(
        base_commit=merge_base,
        head_commit=head,
        acceptance_criteria=github_api(
            f"{root}/contents/acceptance.txt?ref={merge_base}", "-H", raw
        ),
        api_contract=github_api(
            f"{root}/contents/api-contract.txt?ref={merge_base}", "-H", raw
        ),
        diff=diff,
    )
    request = ReviewRequest.model_validate(
        {
            "protocol_version": "1",
            "source": inputs.model_dump_json(),
            "effort": effort,
            "structured": True,
        }
    )
    digest = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
    job_id = uuid5(
        NAMESPACE_URL,
        f"https://github.com/{repo}/pull/{number}#agentcluster-review-{digest}",
    )
    return job_id, request


def approved_github_url(
    url: str, allowed_repo: str, resource: Literal["pull", "issues"]
) -> tuple[str, str]:
    match = _GITHUB_URL.fullmatch(url)
    if match is None or match[2] != resource:
        raise GitHubReviewError("expected a github.com URL for the requested resource")
    repo, number = match[1].lower(), match[3]
    if repo != allowed_repo.lower() or repo.split("/")[1] in {".", ".."}:
        raise GitHubReviewError("GitHub repository is not approved")
    return repo, number
