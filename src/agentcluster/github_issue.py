"""Submit a fixed review and node-check workflow from an approved issue."""

import argparse
import json
import subprocess
from pathlib import Path
from uuid import UUID

import httpx

from agentcluster.ado_issue import (
    AdoTarget,
    ado_client,
    prepare_ado_issue,
    prepare_ado_target,
)
from agentcluster.client import ClientConfig
from agentcluster.github_review import (
    GitHubReviewError,
    approved_github_url,
    github_api,
    prepare_github_review,
)
from agentcluster.integrations import IntegrationProfile, Provider
from agentcluster.issue_task import IssueTaskError, issue_run, parse_task
from agentcluster.workflow import IssueRunRequest


def prepare_github_issue(
    url: str, allowed_repo: str, effort: str
) -> tuple[UUID, IssueRunRequest]:
    repo, number = approved_github_url(url, allowed_repo, "issues")
    issue_url = f"https://github.com/{repo}/issues/{number}"
    issue = json.loads(
        github_api(
            f"repos/{repo}/issues/{number}",
            "--jq",
            '{state, body, is_pr: has("pull_request")}',
        )
    )
    if (
        not isinstance(issue, dict)
        or issue.get("state") != "open"
        or issue.get("is_pr") is not False
        or not isinstance(body := issue.get("body"), str)
    ):
        raise GitHubReviewError("expected an open GitHub issue with a task description")
    task = parse_task(body)
    pr_repo, pr_number = approved_github_url(task.pull_request, repo, "pull")
    pr_url = f"https://github.com/{pr_repo}/pull/{pr_number}"
    review_id, review = prepare_github_review(pr_url, repo, effort)
    return issue_run(issue_url, pr_url, task, review_id, review)


def configured_profile(client: httpx.Client, provider: Provider) -> IntegrationProfile:
    profiles = client.get("/v1/integrations").raise_for_status().json()
    if provider not in profiles:
        raise IssueTaskError(
            f"configure the {provider} integration or specify its scope"
        )
    return IntegrationProfile.model_validate(profiles[provider])


def configured_ado_target(client: httpx.Client, url: str) -> AdoTarget | None:
    credential = client.get("/v1/integrations/ado/credential")
    if credential.status_code == 404 or not credential.raise_for_status().json().get(
        "configured"
    ):
        return None
    response = client.post(
        "/v1/integrations/ado/resolve", json={"url": url}, timeout=35
    ).raise_for_status()
    return AdoTarget.model_validate_json(response.content)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    submit = commands.add_parser("submit")
    submit.add_argument("url")
    submit.add_argument("--allow-repo", metavar="OWNER/REPO")
    ado = commands.add_parser("submit-ado")
    ado.add_argument("url")
    ado.add_argument("--allow-project", metavar="ORG/PROJECT")
    ado.add_argument("--allow-repo", metavar="REPOSITORY")
    ado.add_argument("--checkout", required=True, type=Path)
    for command in (submit, ado):
        command.add_argument("--effort", choices=("low", "medium", "high"))
    commands.add_parser("status").add_argument("run_id", type=UUID)
    args = parser.parse_args()
    try:
        config = ClientConfig.model_validate_json(args.config.read_bytes())
        with config.connect() as client:
            if args.command == "status":
                print(
                    client.get(f"/v1/workflows/{args.run_id}").raise_for_status().text
                )
                return
            if args.command == "submit":
                profile = (
                    configured_profile(client, "github")
                    if args.allow_repo is None
                    else None
                )
                run_id, request = prepare_github_issue(
                    args.url,
                    profile.repository if profile else args.allow_repo,
                    args.effort or (profile.effort if profile else "low"),
                )
            else:
                if (args.allow_repo is None) != (args.allow_project is None):
                    raise IssueTaskError(
                        "provide both --allow-project and --allow-repo to override the ADO profile"
                    )
                profile = (
                    configured_profile(client, "ado")
                    if args.allow_repo is None
                    else None
                )
                target = configured_ado_target(client, args.url) if profile else None
                effort = args.effort or (profile.effort if profile else "low")
                if target:
                    run_id, request = prepare_ado_target(target, args.checkout, effort)
                else:
                    with ado_client() as source:
                        run_id, request = prepare_ado_issue(
                            source,
                            args.url,
                            f"{profile.organization}/{profile.project}"
                            if profile
                            else args.allow_project,
                            profile.repository if profile else args.allow_repo,
                            args.checkout,
                            effort,
                        )
            client.put(
                f"/v1/issue-runs/{run_id}", content=request.model_dump_json()
            ).raise_for_status()
            print(run_id)
    except (GitHubReviewError, IssueTaskError) as exc:
        parser.exit(1, f"Issue operation failed ({exc})\n")
    except (OSError, ValueError, httpx.HTTPError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Issue operation failed ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
