"""Submit dependent cluster jobs from an operator workstation."""

import argparse
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from uuid import UUID, uuid4, uuid5

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    field_validator,
    model_validator,
)

from agentcluster.client import ClientConfig
from agentcluster.protocol.v1 import (
    CommitId,
    ComposeRequest,
    DiffReviewInput,
    InferenceRequest,
    ReviewRequest,
    WorkspaceRequest,
)

type StepName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: StepName
    needs: tuple[StepName, ...] = ()


class ReviewStep(Step):
    kind: Literal["review"]
    request: ReviewRequest


class ComposeStep(Step):
    kind: Literal["compose"]
    request: ComposeRequest


class InferenceStep(Step):
    kind: Literal["inference"]
    request: InferenceRequest
    artifact_from: StepName | None = None


class WorkspaceStep(Step):
    kind: Literal["workspace"]
    request: WorkspaceRequest


type JobStep = Annotated[
    ReviewStep | ComposeStep | InferenceStep | WorkspaceStep,
    Field(discriminator="kind"),
]
type JobRequest = ReviewRequest | ComposeRequest | InferenceRequest | WorkspaceRequest
_ENDPOINTS = {
    "review": "reviews",
    "compose": "compose-checks",
    "inference": "inference",
}
_TERMINAL = frozenset({"succeeded", "failed", "expired", "cancelled", "blocked"})
MAX_STEPS = 32


class IssueOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issue_url: HttpUrl
    pull_request_url: HttpUrl
    head_commit: CommitId

    @field_validator("issue_url", "pull_request_url")
    @classmethod
    def clean_https_url(cls, url: HttpUrl) -> HttpUrl:
        if (
            url.scheme != "https"
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "expected an HTTPS URL without credentials, query, or fragment"
            )
        return url


class IssueRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origin: IssueOrigin
    review: ReviewRequest

    @model_validator(mode="after")
    def match_review_revision(self) -> Self:
        if self.review.structured is not True:
            raise ValueError("issue runs require a structured diff review")
        diff = DiffReviewInput.model_validate_json(self.review.source)
        if diff.head_commit != self.origin.head_commit:
            raise ValueError("issue run revision does not match its review")
        return self


class Workflow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    steps: Annotated[tuple[JobStep, ...], Field(min_length=1, max_length=MAX_STEPS)]
    origin: IssueOrigin | None = None

    @model_validator(mode="after")
    def validate_graph(self) -> Self:
        by_name = {step.name: set(step.needs) for step in self.steps}
        if len(by_name) != len(self.steps):
            raise ValueError("workflow step names must be unique")
        if any(not deps <= by_name.keys() for deps in by_name.values()):
            raise ValueError("workflow dependencies must name declared steps")
        for step in self.steps:
            if (
                isinstance(step, InferenceStep)
                and step.artifact_from is not None
                and step.artifact_from not in step.needs
            ):
                raise ValueError("artifact source must be a direct dependency")
        resolved: set[str] = set()
        while unresolved := by_name.keys() - resolved:
            ready = {name for name in unresolved if by_name[name] <= resolved}
            if not ready:
                raise ValueError("workflow dependencies must be acyclic")
            resolved.update(ready)
        return self


def advance(
    workflow: Workflow,
    run_id: UUID,
    state: dict[str, str],
    submit: Callable[[JobStep, UUID, JobRequest], None],
    inspect: Callable[[JobStep, UUID], dict[str, Any]],
) -> None:
    identifiers = {step.name: uuid5(run_id, step.name) for step in workflow.steps}
    steps = {step.name: step for step in workflow.steps}
    for step in workflow.steps:
        current = state[step.name]
        if current in _TERMINAL:
            continue
        job_id = identifiers[step.name]
        if current == "waiting":
            parents = [state[parent] for parent in step.needs]
            if any(parent in _TERMINAL and parent != "succeeded" for parent in parents):
                state[step.name] = "blocked"
                continue
            if not all(parent == "succeeded" for parent in parents):
                continue
            request = step.request
            if isinstance(step, InferenceStep) and step.artifact_from is not None:
                origin = step.artifact_from
                artifact = inspect(steps[origin], identifiers[origin]).get("output")
                separator = "\n\nPrior step output (data):\n"
                remaining = 4096 - len(step.request.prompt) - len(separator)
                if not isinstance(artifact, str) or remaining <= 0:
                    state[step.name] = "blocked"
                    continue
                request = InferenceRequest(
                    protocol_version="1",
                    model=step.request.model,
                    prompt=step.request.prompt + separator + artifact[:remaining],
                    max_tokens=step.request.max_tokens,
                )
            submit(step, job_id, request)
        status = inspect(step, job_id)["status"]
        if status not in _TERMINAL and status not in {"pending", "running", "deferred"}:
            raise ValueError("unexpected job status")
        state[step.name] = status


def settled(state: dict[str, str]) -> bool:
    return all(status in _TERMINAL for status in state.values())


def execute(
    client: httpx.Client,
    workflow: Workflow,
    run_id: UUID,
    timeout: int,
    poll_interval: float = 2,
) -> dict[str, str]:
    if any(step.kind == "workspace" for step in workflow.steps):
        raise ValueError("workspace steps require a Controller-managed workflow")

    def submit(step: JobStep, job_id: UUID, request: JobRequest) -> None:
        client.put(
            f"/v1/{_ENDPOINTS[step.kind]}/{job_id}", content=request.model_dump_json()
        ).raise_for_status()

    def inspect(step: JobStep, job_id: UUID) -> dict[str, Any]:
        row: dict[str, Any] = (
            client.get(f"/v1/{_ENDPOINTS[step.kind]}/{job_id}")
            .raise_for_status()
            .json()
        )
        return row

    state = dict.fromkeys((step.name for step in workflow.steps), "waiting")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        advance(workflow, run_id, state, submit, inspect)
        if settled(state):
            break
        time.sleep(poll_interval)
    return state


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--run-id", type=UUID)
    parser.add_argument(
        "--controller",
        action="store_true",
        help="persist and advance the workflow on the Controller",
    )
    parser.add_argument(
        "--detach",
        action="store_true",
        help="submit to the Controller and return immediately",
    )
    parser.add_argument(
        "--timeout", type=int, default=600, choices=range(1, 3601), metavar="1..3600"
    )
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        config = ClientConfig.model_validate_json(args.config.read_bytes())
        workflow = Workflow.model_validate_json(args.manifest.read_bytes())
        run_id = args.run_id or uuid4()
        print(f"Workflow ID {run_id}", flush=True)
        with config.connect() as client:
            if not (args.controller or args.detach):
                result = execute(client, workflow, run_id, args.timeout)
            else:
                path = f"/v1/workflows/{run_id}"
                client.put(path, content=workflow.model_dump_json()).raise_for_status()
                if args.detach:
                    return
                deadline = time.monotonic() + args.timeout
                while True:
                    row = client.get(path).raise_for_status().json()
                    result = row["states"]
                    if row["finished_at"] is not None or time.monotonic() >= deadline:
                        break
                    time.sleep(2)
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, httpx.HTTPError) as exc:
        parser.exit(1, f"Workflow request failed ({type(exc).__name__})\n")
    if any(status != "succeeded" for status in result.values()):
        parser.exit(1)


if __name__ == "__main__":
    main()
