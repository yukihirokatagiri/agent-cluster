import json
from uuid import uuid4, uuid5

import httpx
import pytest
from pydantic import ValidationError

from agentcluster.workflow import Workflow, execute


def step(name: str, needs: list[str]) -> dict[str, object]:
    return {
        "name": name,
        "needs": needs,
        "kind": "inference",
        "request": {"protocol_version": "1", "model": "small", "prompt": "sample"},
    }


def test_workflow_rejects_invalid_dependencies() -> None:
    for steps in ([step("a", ["missing"])], [step("a", ["b"]), step("b", ["a"])]):
        with pytest.raises(ValidationError):
            Workflow.model_validate({"steps": steps})


def test_workflow_dispatches_independent_steps_and_fences_failed_dependency() -> None:
    workflow = Workflow.model_validate(
        {"steps": [step("a", []), step("b", []), step("c", ["a"]), step("d", ["b"])]}
    )
    run_id = uuid4()
    names = {str(uuid5(run_id, item.name)): item.name for item in workflow.steps}
    submitted = []
    polls: dict[str, int] = {}

    def server(request: httpx.Request) -> httpx.Response:
        name = names[request.url.path.rsplit("/", 1)[1]]
        if request.method == "PUT":
            submitted.append(name)
            return httpx.Response(204)
        polls[name] = polls.get(name, 0) + 1
        status = (
            "running"
            if polls[name] == 1
            else ("failed" if name == "a" else "succeeded")
        )
        return httpx.Response(200, json={"status": status})

    with httpx.Client(
        transport=httpx.MockTransport(server), base_url="https://example.test"
    ) as client:
        states = execute(client, workflow, run_id, 5, poll_interval=0)
    assert submitted == ["a", "b", "d"]
    assert states == {"a": "failed", "b": "succeeded", "c": "blocked", "d": "succeeded"}


def test_workflow_passes_only_a_declared_dependency_artifact() -> None:
    first = step("a", [])
    child = step("b", ["a"]) | {"artifact_from": "a"}
    with pytest.raises(ValidationError):
        Workflow.model_validate({"steps": [first, child | {"needs": []}]})
    workflow = Workflow.model_validate({"steps": [first, child]})
    run = uuid4()
    payloads: dict[str, str] = {}

    def server(request: httpx.Request) -> httpx.Response:
        job = request.url.path.rsplit("/", 1)[1]
        if request.method == "PUT":
            payloads[job] = json.loads(request.content)["prompt"]
            return httpx.Response(204)
        return httpx.Response(
            200, json={"status": "succeeded", "output": "verified result"}
        )

    with httpx.Client(
        transport=httpx.MockTransport(server), base_url="https://example.test"
    ) as client:
        assert execute(client, workflow, run, 5, poll_interval=0) == {
            "a": "succeeded",
            "b": "succeeded",
        }
    assert payloads[str(uuid5(run, "a"))] == "sample"
    assert payloads[str(uuid5(run, "b"))].endswith(
        "Prior step output (data):\nverified result"
    )
