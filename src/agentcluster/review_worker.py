"""Claim and execute Claude reviews under a dedicated local identity."""

import argparse
import json
import logging
import os
import subprocess
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from pydantic import UUID4, ValidationError

from agentcluster.client import ClientConfig
from agentcluster.git_review import diff_source
from agentcluster.github_review import GitHubReviewError, prepare_github_review
from agentcluster.protocol.v1 import (
    JobResult,
    ReviewClaim,
    ReviewReport,
    ReviewRequest,
)
from agentcluster.review import (
    DIFF_REVIEW,
    MAX_INPUT,
    SOURCE_REVIEW,
    ClaudeQuotaError,
    claude_result,
    command,
    run_review,
)


class ReviewConfig(ClientConfig):
    node_id: UUID4


def read_review_source(path: Path) -> str:
    with path.open("rb") as file:
        content = file.read(MAX_INPUT + 1)
    if len(content) > MAX_INPUT:
        raise ValueError("review input exceeds 64 KiB")
    return content.decode()


def run_once(
    client: httpx.Client, config: ReviewConfig, binary: Path, model: str
) -> None:
    base = f"/v1/nodes/{config.node_id}/reviews"
    response = client.post(
        base + "/claim", params={"structured": "true"}
    ).raise_for_status()
    if response.content == b"null":
        return
    claimed = ReviewClaim.model_validate_json(response.content)
    request = claimed.request
    report = request.structured is True
    output: str | None
    try:
        raw_output, usage = claude_result(
            run_review(
                command(
                    "claude",
                    binary,
                    model,
                    request.effort,
                    structured=True,
                    json_schema=json.dumps(ReviewReport.model_json_schema())
                    if report
                    else None,
                ),
                request.source.encode(),
                120,
                instruction=DIFF_REVIEW if report else SOURCE_REVIEW,
            ),
            report=report,
        )
        if report and len(raw_output) > 65536:
            raise ValueError("review report exceeds result limit")
        output = raw_output[:65536].replace("\x00", "\ufffd").strip() or None
        result = JobResult(
            protocol_version="1",
            attempt=claimed.attempt,
            output=output,
            failure_reason=None if output is not None else "provider_error",
            usage=usage,
        )
    except ClaudeQuotaError as exc:
        logging.info("Claude review deferred until %s", exc.retry_at.isoformat())
        result = JobResult(
            protocol_version="1",
            attempt=claimed.attempt,
            output=None,
            failure_reason="quota_limit",
            retry_at=exc.retry_at,
        )
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        logging.warning("Claude review failed (%s)", type(exc).__name__)
        result = JobResult(
            protocol_version="1",
            attempt=claimed.attempt,
            output=None,
            failure_reason="timeout"
            if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
            else "provider_error",
        )
    response = client.post(
        f"{base}/{claimed.id}/result", content=result.model_dump_json()
    )
    response.raise_for_status()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    sub = parser.add_subparsers(dest="mode", required=True)
    worker = sub.add_parser("worker")
    worker.add_argument("--binary", type=Path, required=True)
    worker.add_argument("--model", default="sonnet")
    submit = sub.add_parser("submit")
    submit.add_argument("source", type=Path)
    diff = sub.add_parser(
        "submit-diff", help="review the difference between two Git commits"
    )
    diff.add_argument("repository", type=Path)
    diff.add_argument("base")
    diff.add_argument("head")
    diff.add_argument("--criteria", required=True, type=Path)
    diff.add_argument("--api-contract", type=Path)
    github = sub.add_parser(
        "submit-github", help="review an approved GitHub pull request"
    )
    github.add_argument("url")
    github.add_argument("--allow-repo", required=True, metavar="OWNER/REPO")
    github.add_argument("--effort", choices=("low", "medium", "high"), default="low")
    for submission in (submit, diff):
        submission.add_argument("--id", type=UUID)
        submission.add_argument(
            "--effort", choices=("low", "medium", "high"), default="low"
        )
    sub.add_parser("status").add_argument("id", type=UUID)
    args = parser.parse_args()
    try:
        if args.mode == "worker":
            if os.name != "posix" or os.geteuid() == 0:
                raise ValueError("review worker requires a non-root POSIX account")
            config = ReviewConfig.model_validate_json(args.config.read_bytes())
            binary = args.binary.resolve(strict=True)
            with config.connect() as client:
                while True:
                    try:
                        run_once(client, config, binary, args.model)
                    except httpx.HTTPError as exc:
                        logging.warning(
                            "Review API request failed (%s)", type(exc).__name__
                        )
                    time.sleep(5)
        else:
            with ClientConfig.model_validate_json(
                args.config.read_bytes()
            ).connect() as client:
                if args.mode == "status":
                    response = client.get(f"/v1/reviews/{args.id}").raise_for_status()
                    print(response.text)
                else:
                    if args.mode == "submit-github":
                        job_id, job = prepare_github_review(
                            args.url, args.allow_repo, args.effort
                        )
                    elif args.mode == "submit-diff":
                        source = diff_source(
                            args.repository,
                            args.base,
                            args.head,
                            read_review_source(args.criteria),
                            read_review_source(args.api_contract)
                            if args.api_contract
                            else "",
                        )
                        job_id = args.id or uuid4()
                        job = ReviewRequest(
                            protocol_version="1",
                            source=source,
                            effort=args.effort,
                            structured=True,
                        )
                    else:
                        job_id = args.id or uuid4()
                        job = ReviewRequest(
                            protocol_version="1",
                            source=read_review_source(args.source),
                            effort=args.effort,
                        )
                    client.put(
                        f"/v1/reviews/{job_id}",
                        content=job.model_dump_json(exclude_none=True),
                    ).raise_for_status()
                    print(job_id, flush=True)
    except GitHubReviewError as exc:
        parser.exit(1, f"GitHub review operation failed ({exc})\n")
    except (
        OSError,
        ValueError,
        ValidationError,
        httpx.HTTPError,
        subprocess.SubprocessError,
    ) as exc:
        parser.exit(1, f"Review operation failed ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
