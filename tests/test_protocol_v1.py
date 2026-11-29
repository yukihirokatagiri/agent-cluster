import json

import pytest
from pydantic import BaseModel, ValidationError

from agentcluster.protocol.v1 import (
    HardwareInventory,
    Heartbeat,
    NodeIdentity,
    ResourceSnapshot,
    RuntimeCapability,
)

NODE_ID = "00000000-0000-4000-8000-000000000001"
IDENTITY = {
    "protocol_version": "1",
    "node_id": NODE_ID,
    "hostname": "worker.example",
    "os": "Linux",
    "architecture": "x86_64",
    "agent_version": "0.1.0.dev0",
}
INVENTORY = {
    "protocol_version": "1",
    "gpu_probe": "ok",
    "gpus": [{"device_id": "gpu-0", "compute_ready": False}],
    "logical_cores": 8,
    "memory_total_bytes": 2**34,
}
RUNTIME = {"protocol_version": "1", "name": "example-tool", "presence": "present"}
SAMPLE = {
    "protocol_version": "1",
    "sampled_at": "2026-01-01T00:00:00Z",
    "memory_available_bytes": 0,
    "cpu_utilization_percent": 100,
    "gpu_samples": [{"device_id": "gpu-0", "utilization_percent": 0}],
}
BEAT = {"protocol_version": "1", "node_id": NODE_ID, "snapshot": SAMPLE}


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (NodeIdentity, IDENTITY),
        (HardwareInventory, INVENTORY),
        (RuntimeCapability, RUNTIME),
        (ResourceSnapshot, SAMPLE),
        (Heartbeat, BEAT),
    ],
)
def test_wire_round_trip(model: type[BaseModel], payload: dict[str, object]) -> None:
    parsed = model.model_validate_json(json.dumps(payload))
    encoded = parsed.model_dump_json(exclude_unset=True)
    assert json.loads(encoded) == payload
    assert model.model_validate_json(encoded) == parsed
    assert "protocol_version" in model.model_json_schema()["required"]


def test_hostname_change_preserves_node_identity() -> None:
    original = NodeIdentity.model_validate_json(json.dumps(IDENTITY))
    renamed = NodeIdentity.model_validate_json(
        json.dumps(IDENTITY | {"hostname": "renamed.example"})
    )
    assert original.node_id == renamed.node_id


def test_unknown_and_empty_measurements_are_distinct() -> None:
    denied = HardwareInventory(protocol_version="1", gpu_probe="permission_denied")
    absent = HardwareInventory(protocol_version="1", gpu_probe="ok", gpus=())
    assert denied.gpus is None
    assert absent.gpus == ()
    snapshot = ResourceSnapshot.model_validate_json(json.dumps(SAMPLE))
    assert snapshot.memory_available_bytes == 0
    assert snapshot.available_slots is None


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (NodeIdentity, {k: v for k, v in IDENTITY.items() if k != "protocol_version"}),
        (NodeIdentity, IDENTITY | {"protocol_version": 1}),
        (NodeIdentity, IDENTITY | {"node_id": "worker.example"}),
        (NodeIdentity, IDENTITY | {"node_id": "00000000-0000-0000-0000-000000000000"}),
        (NodeIdentity, IDENTITY | {"hostname": " "}),
        (NodeIdentity, IDENTITY | {"node_id": None}),
        (HardwareInventory, INVENTORY | {"gpu_probe": "error"}),
        (HardwareInventory, INVENTORY | {"gpus": None}),
        (HardwareInventory, INVENTORY | {"gpus": [{"device_id": "a"}] * 2}),
        (HardwareInventory, INVENTORY | {"logical_cores": True}),
        (HardwareInventory, INVENTORY | {"memory_total_bytes": 0}),
        (RuntimeCapability, RUNTIME | {"presence": "unknown", "version": "1.2"}),
        (RuntimeCapability, RUNTIME | {"presence": "absent", "version": "1.2"}),
        (RuntimeCapability, RUNTIME | {"token": "unexpected"}),
        (ResourceSnapshot, SAMPLE | {"sampled_at": "2026-01-01T00:00:00"}),
        (ResourceSnapshot, SAMPLE | {"sampled_at": 10}),
        (ResourceSnapshot, SAMPLE | {"memory_available_bytes": -1}),
        (ResourceSnapshot, SAMPLE | {"available_slots": "0"}),
        (ResourceSnapshot, SAMPLE | {"cpu_utilization_percent": 101}),
        (ResourceSnapshot, SAMPLE | {"cpu_utilization_percent": float("nan")}),
        (ResourceSnapshot, SAMPLE | {"gpu_samples": [{"device_id": "a"}] * 2}),
        (Heartbeat, BEAT | {"snapshot": SAMPLE | {"protocol_version": "2"}}),
        (Heartbeat, BEAT | {"snapshot": SAMPLE | {"extra": True}}),
    ],
)
def test_reject_invalid_payload(
    model: type[BaseModel], payload: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate_json(json.dumps(payload))
