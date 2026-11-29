import platform
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from agentcluster import discovery


@pytest.mark.skipif(
    platform.system() not in ("Windows", "Darwin"),
    reason="native Windows or macOS smoke",
)
def test_native_discovery(tmp_path: Path) -> None:
    report = discovery.discover(tmp_path)
    assert report.os == platform.system()
    assert report.architecture
    assert report.hardware.logical_cores and report.hardware.memory_total_bytes
    assert report.hardware.workspace_total_bytes
    assert report.hardware.gpu_probe == "unsupported"


def test_nvidia_metrics_match_pci_and_preserve_unknowns() -> None:
    metrics = discovery._nvidia_metrics(
        "00000000:01:00.0, NVIDIA Example, 6144, 580.12, 0, 5921\n"
        "0000:03:00.0, [N/A], [N/A], [N/A], 101, [N/A]\n"
        "invalid, Ignored, 1, 2, 3, 4\n"
    )
    gpu, sample = metrics["0000:01:00.0"]
    assert gpu.vram_total_bytes == 6144 * 1048576
    assert gpu.driver_version == "580.12" and gpu.compute_ready is None
    assert (
        sample.utilization_percent == 0
        and sample.vram_available_bytes == 5921 * 1048576
    )
    unknown, missing = metrics["0000:03:00.0"]
    assert unknown.model is None and unknown.vram_total_bytes is None
    assert missing.utilization_percent is None and missing.vram_available_bytes is None
    assert len(metrics) == 2


def test_cpu_counts_physical_cores_across_sockets() -> None:
    blocks = [
        f"processor : {i}\nmodel name : Example CPU\nphysical id : {socket}\ncore id : 0"
        for i, socket in enumerate([0, 0, 1, 1])
    ]
    assert discovery._cpu_info("\n\n".join(blocks)) == ("Example CPU", 2, 4)
    assert discovery._cpu_info("processor : 0\n") == (None, None, 1)
    assert discovery._cpu_info("") == (None, None, None)


def test_meminfo_units_missing_and_zero() -> None:
    text = "MemTotal: 4096 kB\nMemAvailable: 0 kB\n"
    assert discovery._mem_bytes(text, "MemTotal") == 4096 * 1024
    assert discovery._mem_bytes(text, "MemAvailable") == 0
    assert discovery._mem_bytes("MemAvailable: 8 MB", "MemAvailable") is None


def test_gpu_pci_fixture_with_and_without_display(tmp_path: Path) -> None:
    bus, dxg = tmp_path / "pci", tmp_path / "dxg"
    assert discovery._gpu_inventory(bus, dxg) == ("unsupported", None)
    device = bus / "0000:01:00.0"
    device.mkdir(parents=True)
    (device / "class").write_text("0x020000")
    assert discovery._gpu_inventory(bus, dxg) == ("ok", ())
    (device / "class").write_text("0x030200")
    assert discovery._gpu_inventory(bus, dxg) == ("error", None)
    (device / "device").write_text("0x0001")
    (device / "vendor").write_text("0x0002")
    status, devices = discovery._gpu_inventory(bus, dxg)
    assert status == "ok" and devices and len(devices) == 1
    gpu = devices[0]
    assert (gpu.device_id, gpu.model, gpu.vendor) == (device.name, "0x0001", "0x0002")
    assert gpu.compute_ready is None and gpu.driver_version is None
    dxg.touch()
    assert discovery._gpu_inventory(bus, dxg) == ("unsupported", None)


def test_gpu_permission_failure_is_unknown(tmp_path: Path) -> None:
    with patch.object(Path, "iterdir", side_effect=PermissionError):
        assert discovery._gpu_inventory(tmp_path, tmp_path / "missing") == (
            "permission_denied",
            None,
        )


def test_docker_missing_and_permission_denied(tmp_path: Path) -> None:
    assert discovery._docker_cli((tmp_path,)).presence == "absent"
    with patch.object(Path, "stat", side_effect=PermissionError):
        assert discovery._docker_cli((tmp_path,)).presence == "unknown"


@pytest.mark.parametrize(
    ("status", "output", "expected"),
    [
        (0, b"Docker version 27.1.0, build abc", "27.1.0"),
        (1, b"failed", None),
        (0, b"unexpected data", None),
    ],
)
def test_docker_version_probe(
    tmp_path: Path, status: int, output: bytes, expected: str | None
) -> None:
    binary = tmp_path / "docker"
    binary.touch(mode=0o755)
    with patch.object(
        subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], status, stdout=output),
    ) as run:
        capability = discovery._docker_cli((tmp_path,))
    assert capability.presence == "present" and capability.version == expected
    assert run.call_args.args[0] == [binary, "--version"]
    assert run.call_args.kwargs["timeout"] > 0
    assert set(run.call_args.kwargs["env"]) == {"LC_ALL", "PATH"}
    with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired([], 2)):
        assert discovery._docker_cli((tmp_path,)).version is None


def test_cli_reports_partial_inventory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["agentcluster-discover", "--workspace", str(tmp_path / "missing")]
    )
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    with (
        patch.object(Path, "read_text", side_effect=PermissionError),
        patch.object(discovery, "_gpu_inventory", return_value=("unsupported", None)),
        patch.object(
            discovery, "_docker_cli", return_value=discovery._docker_cli((tmp_path,))
        ),
    ):
        discovery.main()
    report = discovery.DiscoveryReport.model_validate_json(capsys.readouterr().out)
    assert (report.os, report.architecture) == ("Linux", "x86_64")
    assert (
        report.hardware.logical_cores is None
        and report.hardware.memory_total_bytes is None
    )
    assert (
        report.hardware.workspace_total_bytes is None
        and report.snapshot.workspace_available_bytes is None
    )
    assert report.hardware.gpu_probe == "unsupported" and report.hardware.gpus is None
    assert report.snapshot.sampled_at.utcoffset() is not None
    assert report.runtimes[0].name == "python" and report.runtimes[0].version
