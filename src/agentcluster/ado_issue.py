"""Resolve a work item and pinned Azure DevOps PR into an AgentCluster run."""

import hashlib
import json
import os
import re
from difflib import unified_diff
from html.parser import HTMLParser
from pathlib import Path
from time import monotonic
from typing import Literal
from urllib.parse import quote, unquote, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from pydantic import BaseModel, ConfigDict

from agentcluster.git_review import diff_source, read_git
from agentcluster.integrations import IntegrationProfile
from agentcluster.issue_task import IssueTask, IssueTaskError, issue_run, parse_task
from agentcluster.protocol.v1 import CommitId, DiffReviewInput, ReviewRequest
from agentcluster.review import MAX_INPUT
from agentcluster.workflow import IssueRunRequest

ADO_ORIGIN = "https://dev.azure.com"


class AdoTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    issue_url: str
    pull_request_url: str
    head: CommitId
    target: CommitId


class AdoScopeError(IssueTaskError):
    def __init__(
        self, area: Literal["code", "work_items"], status: int | None = None
    ) -> None:
        super().__init__(f"Azure DevOps {area} read verification failed")
        self.area = area
        self.status = status


class _Description(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"br", "div", "p", "pre", "li"}:
            self.parts.append("\n- " if tag == "li" else "\n")
        elif tag == "code":
            self.parts.append("`")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"div", "p", "pre", "li"}:
            self.parts.append("\n")
        elif tag == "code":
            self.parts.append("`")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def ado_client(pat: str | None = None) -> httpx.Client:
    if pat is not None:
        headers = {}
        auth = httpx.BasicAuth("", pat)
    elif bearer := os.environ.get("ADO_ACCESS_TOKEN"):
        headers = {"Authorization": f"Bearer {bearer}"}
        auth = None
    elif pat := os.environ.get("ADO_PAT"):
        headers = {}
        auth = httpx.BasicAuth("", pat)
    else:
        raise IssueTaskError(
            "set ADO_ACCESS_TOKEN or ADO_PAT on the operator workstation"
        )
    headers.update({"Accept": "application/json", "X-TFS-FedAuthRedirect": "Suppress"})
    return httpx.Client(
        base_url=ADO_ORIGIN, headers=headers, auth=auth, timeout=15, trust_env=False
    )


def _segments(url: str) -> list[str]:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "dev.azure.com"
        or parsed.query
        or parsed.fragment
    ):
        raise IssueTaskError("expected an Azure DevOps Services URL")
    parts = [
        unquote(part, errors="strict") for part in parsed.path.strip("/").split("/")
    ]
    if any(
        not part or part in {".", ".."} or re.search(r"[/\\\x00-\x1f\x7f]", part)
        for part in parts
    ):
        raise IssueTaskError("invalid Azure DevOps URL path")
    return parts


def _read(
    client: httpx.Client, endpoint: str, limit: int, accept: str, **params: str
) -> bytes:
    with client.stream(
        "GET",
        endpoint,
        params={"api-version": "7.1", **params},
        headers={"Accept": accept},
    ) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > limit:
                raise IssueTaskError("Azure DevOps response exceeds its size limit")
            data.extend(chunk)
    return bytes(data)


def _get(client: httpx.Client, path: str, **params: str) -> object:
    return json.loads(_read(client, path, 256 * 1024, "application/json", **params))


def verify_ado_scope(client: httpx.Client, profile: IntegrationProfile) -> None:
    project = "/".join(
        quote(value, safe="")
        for value in (profile.organization or "", profile.project or "")
    )
    repository = quote(profile.repository, safe="")
    try:
        details = _get(client, f"/{project}/_apis/git/repositories/{repository}")
    except httpx.HTTPStatusError as exc:
        raise AdoScopeError("code", exc.response.status_code) from exc
    except ValueError as exc:
        raise AdoScopeError("code") from exc
    if (
        not isinstance(details, dict)
        or str(details.get("name")).casefold() != profile.repository.casefold()
    ):
        raise AdoScopeError("code")
    try:
        work = _get(client, f"/{project}/_apis/wit/queries", **{"$depth": "0"})
    except httpx.HTTPStatusError as exc:
        raise AdoScopeError("work_items", exc.response.status_code) from exc
    except ValueError as exc:
        raise AdoScopeError("work_items") from exc
    if not isinstance(work, dict) or not isinstance(work.get("value"), list):
        raise AdoScopeError("work_items")


def resolve_ado_issue(
    client: httpx.Client,
    url: str,
    allowed_project: str,
    allowed_repo: str,
) -> AdoTarget:
    item = _segments(url)
    if (
        len(item) != 5
        or item[2:4] != ["_workitems", "edit"]
        or not re.fullmatch(r"[1-9][0-9]{0,9}", item[4])
    ):
        raise IssueTaskError("expected a Work Item edit URL")
    if "/".join(item[:2]).casefold() != allowed_project.casefold():
        raise IssueTaskError("the Azure DevOps project is not approved")
    project = "/".join(quote(part, safe="") for part in item[:2])
    work = _get(
        client, f"/{project}/_apis/wit/workitems/{item[4]}", fields="System.Description"
    )
    if (
        not isinstance(work, dict)
        or not isinstance(fields := work.get("fields"), dict)
        or not isinstance(description := fields.get("System.Description"), str)
    ):
        raise IssueTaskError("the Work Item requires a task description")
    parser = _Description()
    parser.feed(description)
    parser.close()
    task = parse_task("".join(parser.parts))
    pr = _segments(task.pull_request)
    if (
        len(pr) != 6
        or pr[2] != "_git"
        or pr[4] != "pullrequest"
        or not re.fullmatch(r"[1-9][0-9]{0,9}", pr[5])
    ):
        raise IssueTaskError("expected a repository pull request URL")
    if (
        "/".join(pr[:2]).casefold() != allowed_project.casefold()
        or pr[3].casefold() != allowed_repo.casefold()
    ):
        raise IssueTaskError("the pull request repository is not approved")
    repo_path = quote(pr[3], safe="")
    details = _get(
        client, f"/{project}/_apis/git/repositories/{repo_path}/pullrequests/{pr[5]}"
    )
    if (
        not isinstance(details, dict)
        or details.get("status") != "active"
        or details.get("forkSource")
        or details.get("hasMultipleMergeBases")
        or not isinstance(repo := details.get("repository"), dict)
        or str(repo.get("name")).casefold() != allowed_repo.casefold()
    ):
        raise IssueTaskError(
            "expected an active PR from a branch in the approved repository"
        )
    source, target = (
        details.get(field)
        for field in ("lastMergeSourceCommit", "lastMergeTargetCommit")
    )
    if not isinstance(source, dict) or source.get("commitId") != task.head:
        raise IssueTaskError("the PR head changed since the task was prepared")
    target_sha = target.get("commitId") if isinstance(target, dict) else None
    if not isinstance(target_sha, str) or not re.fullmatch(r"[a-f0-9]{40}", target_sha):
        raise IssueTaskError("ADO did not provide a valid target commit")
    return AdoTarget(
        issue_url=f"{ADO_ORIGIN}/{project}/_workitems/edit/{item[4]}",
        pull_request_url=f"{ADO_ORIGIN}/{project}/_git/{repo_path}/pullrequest/{pr[5]}",
        head=task.head,
        target=target_sha,
    )


def prepare_ado_target(
    target: AdoTarget, checkout: Path, effort: str
) -> tuple[UUID, IssueRunRequest]:
    bases = read_git(
        checkout, "merge-base", "--all", target.target, target.head
    ).splitlines()
    if len(bases) != 1 or not re.fullmatch(r"[a-f0-9]{40}", bases[0]):
        raise IssueTaskError("expected one Git merge base for the PR")
    base = bases[0]
    criteria = read_git(checkout, "show", f"{base}:acceptance.txt")
    contract = read_git(checkout, "show", f"{base}:api-contract.txt")
    return _issue_request(
        target, diff_source(checkout, base, target.head, criteria, contract), effort
    )


def _issue_request(
    target: AdoTarget, source: str, effort: str
) -> tuple[UUID, IssueRunRequest]:
    review = ReviewRequest.model_validate(
        {
            "protocol_version": "1",
            "structured": True,
            "effort": effort,
            "source": source,
        }
    )
    digest = hashlib.sha256(review.model_dump_json().encode()).hexdigest()
    review_id = uuid5(
        NAMESPACE_URL, f"{target.pull_request_url}#agentcluster-review-{digest}"
    )
    return issue_run(
        target.issue_url,
        target.pull_request_url,
        IssueTask(target.pull_request_url, target.head),
        review_id,
        review,
    )


def prepare_ado_remote(
    client: httpx.Client, target: AdoTarget, effort: str
) -> tuple[UUID, IssueRunRequest]:
    """Read a small, complete text diff at the fixed commits via Azure Repos."""
    org, project, _, repo, _, _ = _segments(target.pull_request_url)
    root = f"/{quote(org, safe='')}/{quote(project, safe='')}/_apis/git/repositories/{quote(repo, safe='')}"
    deadline = monotonic() + 45
    remaining_bytes = MAX_INPUT

    def item(path: str, revision: str) -> str:
        nonlocal remaining_bytes
        if monotonic() >= deadline:
            raise IssueTaskError("Azure DevOps source retrieval exceeded its deadline")
        data = _read(
            client,
            root + "/items",
            remaining_bytes,
            "application/octet-stream",
            **{
                "path": path,
                "versionDescriptor.version": revision,
                "versionDescriptor.versionType": "commit",
                "download": "true",
            },
        )
        remaining_bytes -= len(data)
        if b"\0" in data:
            raise IssueTaskError("Azure DevOps binary files are unsupported")
        return data.decode("utf-8-sig")

    result = _get(
        client,
        root + "/diffs/commits",
        baseVersion=target.target,
        targetVersion=target.head,
        baseVersionType="commit",
        targetVersionType="commit",
        diffCommonCommit="true",
        **{"$top": "21"},
    )
    if (
        not isinstance(result, dict)
        or result.get("baseCommit") != target.target
        or result.get("targetCommit") != target.head
        or result.get("allChangesIncluded") is not True
        or not isinstance(base := result.get("commonCommit"), str)
        or not re.fullmatch(r"[a-f0-9]{40}", base)
        or not isinstance(changes := result.get("changes"), list)
        or len(changes) > 20
    ):
        raise IssueTaskError("Azure DevOps did not provide a complete bounded diff")

    criteria = item("/acceptance.txt", base)
    contract = item("/api-contract.txt", base)
    diff: dict[str, list[str]] = {}
    for change in changes:
        if not isinstance(change, dict) or not isinstance(
            entry := change.get("item"), dict
        ):
            raise IssueTaskError("Azure DevOps returned an invalid change")
        if entry.get("gitObjectType") == "tree":
            continue
        kind = change.get("changeType")
        path = entry.get("path")
        if (
            entry.get("gitObjectType") != "blob"
            or kind not in ("add", "edit", "delete")
            or not isinstance(path, str)
            or not path.startswith("/")
            or any(part in {"", ".", ".."} for part in path[1:].split("/"))
            or re.search(r"[\\\x00-\x1f\x7f]", path)
            or path in diff
        ):
            raise IssueTaskError("Azure DevOps returned an unsupported file change")
        before = "" if kind == "add" else item(path, base)
        after = "" if kind == "delete" else item(path, target.head)
        before_lines = (
            before.replace("\r\n", "\n").removesuffix("\n").split("\n")
            if before
            else []
        )
        after_lines = (
            after.replace("\r\n", "\n").removesuffix("\n").split("\n") if after else []
        )
        if before_lines == after_lines:
            raise IssueTaskError("Azure DevOps change has no supported text diff")
        diff[path] = list(
            unified_diff(
                before_lines,
                after_lines,
                fromfile="/dev/null" if kind == "add" else "a" + path,
                tofile="/dev/null" if kind == "delete" else "b" + path,
                lineterm="",
            )
        )

    if not criteria.strip() or not diff:
        raise IssueTaskError("expected nonempty acceptance criteria and diff")
    source = DiffReviewInput(
        base_commit=base,
        head_commit=target.head,
        acceptance_criteria=criteria,
        api_contract=contract,
        diff="\n".join(line for path in sorted(diff) for line in diff[path]) + "\n",
    ).model_dump_json()
    if len(source.encode()) > MAX_INPUT:
        raise IssueTaskError("Azure DevOps review input exceeds 64 KiB")
    return _issue_request(target, source, effort)


def prepare_ado_issue(
    client: httpx.Client,
    url: str,
    allowed_project: str,
    allowed_repo: str,
    checkout: Path,
    effort: str,
) -> tuple[UUID, IssueRunRequest]:
    target = resolve_ado_issue(client, url, allowed_project, allowed_repo)
    return prepare_ado_target(target, checkout, effort)
