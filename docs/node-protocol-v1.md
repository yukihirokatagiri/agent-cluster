# Node protocol v1

Import the five wire documents from `agentcluster.protocol.v1`. Producers serialize with `model_dump_json()`. Consumers validate JSON bytes or text with `model_validate_json()`. Each document also exposes its JSON Schema through `model_json_schema()`. The runtime validators additionally check relationships between fields and uniqueness of GPU device IDs.

Every document carries the required JSON string `"protocol_version": "1"`, including a snapshot embedded in a heartbeat. Consumers reject unsupported versions and unknown fields at every level. Freeze the v1 wire shape once deployed. A field addition, change of unit, or change of meaning must use a new version unless existing v1 readers can already accept it. The agent software version advances independently.

| Document | Required fields in addition to the protocol version | Meaning |
| --- | --- | --- |
| `NodeIdentity` | `node_id`, `hostname`, `os`, `architecture`, `agent_version` | Generate a random UUIDv4 once per agent installation and persist it locally across restarts, renames and upgrades. Provision a fresh ID for a cloned installation. The hostname is display metadata. Bind the ID to the authenticated node when registration is implemented. |
| `HardwareInventory` | `gpu_probe`, plus `gpus` when the probe succeeds | Static CPU model, physical/logical core counts, total memory, total workspace filesystem capacity, and GPU inventory. Refresh when capabilities change. |
| `RuntimeCapability` | `name`, `presence` | One runtime per record. Use a stable adapter name and one of `present`, `absent`, or `unknown`. Only a present runtime may report a version. An installed CLI can have an unknown version. Authorization and model access require separate checks. |
| `ResourceSnapshot` | `sampled_at` | Agent sample time with explicit UTC offset. Reports CPU and GPU utilization, available memory and workspace disk, GPU memory availability, running job count, and available slots. |
| `Heartbeat` | `node_id`, `snapshot` | Carries the latest sample and optional execution readiness (`ready`). The controller must use its own receipt time for liveness. A reachable node can report `ready: false`. |

## Measurements and missing data

- Sizes ending in `_bytes` are integer bytes. CPU counts and known total capacities are positive. Available bytes, running jobs and available slots can be zero. Percentages are finite numbers from 0 through 100 inclusive. CPU utilization is normalized across the whole node.
- An omitted optional field and JSON `null` both mean unknown. Zero is a measured quantity. Text fields trim surrounding whitespace and accept 1–256 characters. Numeric fields reject strings and booleans.
- `gpu_probe: "ok"` requires a `gpus` array. An empty array means enumeration succeeded and found no GPUs. Outcomes `not_probed`, `unsupported`, `permission_denied` and `error` require an omitted or null list. Each enumerated device has a unique node-local `device_id`. Reuse the same identifier in `gpu_samples` to join measurements with inventory. The sample array may contain a subset of known devices.
- Device records can carry vendor, model, total VRAM, driver version, and `compute_ready`. Report readiness as true only after validating local compute support. Unknown readiness must never qualify a GPU for work. GPU sample records can carry utilization and available VRAM.
- Capacities and availability refer to the same configured workspace filesystem. A standalone snapshot can arrive before the corresponding inventory refresh. Consumers should compare them only when inventory is current.

## Example heartbeat

```json
{
  "protocol_version": "1",
  "node_id": "00000000-0000-4000-8000-000000000001",
  "ready": true,
  "snapshot": {
    "protocol_version": "1",
    "sampled_at": "2026-01-01T00:00:00Z",
    "memory_available_bytes": 4294967296,
    "available_slots": 0
  }
}
```
