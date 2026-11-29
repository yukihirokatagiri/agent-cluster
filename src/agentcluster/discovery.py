"""One-shot local inventory for Linux, Windows and macOS nodes."""

import argparse
import csv
import os
import platform
import re
import shutil
import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import psutil
from pydantic import BaseModel, ConfigDict

from agentcluster.protocol.v1 import (
    GPUDevice,
    GPUSample,
    HardwareInventory,
    ResourceSnapshot,
    RuntimeCapability,
)


class DiscoveryReport(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    protocol_version: Literal["1"]
    os: str
    architecture: str | None
    hardware: HardwareInventory
    runtimes: tuple[RuntimeCapability, ...]
    snapshot: ResourceSnapshot


def _read_proc(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _cpu_info(text: str) -> tuple[str | None, int | None, int | None]:
    processors = []
    for block in re.split(r"\n\s*\n", text.strip()):
        fields = {}
        for line in block.splitlines():
            key, sep, value = line.partition(":")
            if sep:
                fields[key.strip()] = value.strip()
        if fields.get("processor", "").isdecimal():
            processors.append(fields)
    if not processors:
        return None, None, None
    model = processors[0].get("model name") or None
    cores = {(p.get("physical id", ""), p.get("core id", "")) for p in processors}
    physical = (
        len(cores) if all(a.isdecimal() and b.isdecimal() for a, b in cores) else None
    )
    return model[:256] if model else None, physical, len(processors)


def _mem_bytes(text: str, field: str) -> int | None:
    match = re.search(rf"^{field}:[ \t]*([0-9]+)[ \t]+kB[ \t]*$", text, re.MULTILINE)
    return int(match[1]) * 1024 if match else None


type GPUStatus = Literal["ok", "unsupported", "permission_denied", "error"]


def _nvidia_metrics(text: str) -> dict[str, tuple[GPUDevice, GPUSample]]:
    result: dict[str, tuple[GPUDevice, GPUSample]] = {}
    for row in csv.reader(text.splitlines(), skipinitialspace=True):
        if len(row) != 6:
            continue
        bus, model, total, driver, utilization, free = (value.strip() for value in row)
        match = re.fullmatch(
            r"(?:0000)?([0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7])", bus.lower()
        )
        if not match:
            continue
        device_id = match[1]
        vram_total = (
            int(total) * 1048576 if re.fullmatch(r"[0-9]{1,9}", total) else None
        )
        vram_free = int(free) * 1048576 if re.fullmatch(r"[0-9]{1,9}", free) else None
        gpu_use = int(utilization) if re.fullmatch(r"[0-9]{1,3}", utilization) else -1
        result[device_id] = (
            GPUDevice(
                device_id=device_id,
                vendor="NVIDIA",
                model=model[:256] if model and model != "[N/A]" else None,
                driver_version=driver[:256] if driver and driver != "[N/A]" else None,
                vram_total_bytes=vram_total or None,
            ),
            GPUSample(
                device_id=device_id,
                utilization_percent=float(gpu_use) if 0 <= gpu_use <= 100 else None,
                vram_available_bytes=vram_free,
            ),
        )
    return result


def _query_nvidia() -> dict[str, tuple[GPUDevice, GPUSample]]:
    try:
        text = subprocess.check_output(
            [
                "/usr/bin/nvidia-smi",
                "--query-gpu=pci.bus_id,name,memory.total,driver_version,utilization.gpu,memory.free",
                "--format=csv,noheader,nounits",
            ],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            env={"LC_ALL": "C", "PATH": os.defpath},
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    return _nvidia_metrics(text)


def _gpu_inventory(
    pci_devices: Path, dxg: Path
) -> tuple[GPUStatus, tuple[GPUDevice, ...] | None]:
    try:
        # WSL may expose a GPU through DXG instead of a PCI display function.
        try:
            dxg.stat()
        except FileNotFoundError:
            pass
        else:
            return "unsupported", None
        try:
            devices = sorted(pci_devices.iterdir())
        except FileNotFoundError:
            return "unsupported", None
        if not devices:
            return "unsupported", None
        gpus = []
        for device in devices:
            class_text = (device / "class").read_text().strip()
            if not re.fullmatch(r"0x[0-9a-fA-F]{6}", class_text):
                return "error", None
            pci_class = int(class_text, 16)
            if pci_class >> 16 == 0x03:
                vendor = (device / "vendor").read_text().strip()
                model = (device / "device").read_text().strip()
                if not all(
                    re.fullmatch(r"0x[0-9a-fA-F]{4}", value)
                    for value in (vendor, model)
                ):
                    return "error", None
                gpus.append(
                    GPUDevice(device_id=device.name, vendor=vendor, model=model)
                )
        return "ok", tuple(gpus)
    except PermissionError:
        return "permission_denied", None
    except (OSError, ValueError):
        return "error", None


def _docker_cli(directories: tuple[Path, ...]) -> RuntimeCapability:
    # Search only administrator-managed install directories, independent of the workspace.
    presence: Literal["present", "absent", "unknown"] = "absent"
    version = None
    for directory in directories:
        executable = directory / "docker"
        try:
            mode = executable.stat().st_mode
        except FileNotFoundError:
            continue
        except OSError:
            presence = "unknown"
            continue
        if not stat.S_ISREG(mode) or not os.access(executable, os.X_OK):
            presence = "unknown"
            continue
        presence = "present"
        try:
            result = subprocess.run(
                [executable, "--version"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd="/",
                env={"LC_ALL": "C", "PATH": os.defpath},
                timeout=2,
                check=False,
            )
            match = re.match(
                rb"Docker version ([0-9][0-9A-Za-z.+~-]{0,127})(?:,|\s|$)",
                result.stdout,
            )
            if result.returncode == 0 and match:
                version = match[1].decode("ascii")
        except (OSError, subprocess.TimeoutExpired):
            pass
        break
    return RuntimeCapability(
        protocol_version="1", name="docker-cli", presence=presence, version=version
    )


def sample_resources(
    workspace: Path,
    gpu_samples: tuple[GPUSample, ...] | None = None,
) -> tuple[int | None, int | None, ResourceSnapshot]:
    if platform.system() == "Linux":
        memory = _read_proc(Path("/proc/meminfo"))
        total = _mem_bytes(memory, "MemTotal")
        available = _mem_bytes(memory, "MemAvailable")
    else:
        try:
            memory_info = psutil.virtual_memory()
            total, available = memory_info.total, memory_info.available
        except (OSError, psutil.Error):
            total, available = None, None
    try:
        disk = shutil.disk_usage(workspace)
    except OSError:
        disk = None
    return (
        total or None,
        disk.total if disk and disk.total > 0 else None,
        ResourceSnapshot(
            protocol_version="1",
            sampled_at=datetime.now(UTC),
            memory_available_bytes=available,
            gpu_samples=gpu_samples,
            workspace_available_bytes=disk.free if disk else None,
        ),
    )


def discover(workspace: Path) -> DiscoveryReport:
    operating_system = platform.system()
    if operating_system == "Linux":
        model, physical, logical = _cpu_info(_read_proc(Path("/proc/cpuinfo")))
    else:
        model = platform.processor().strip()[:256] or None
        try:
            physical, logical = psutil.cpu_count(logical=False), psutil.cpu_count()
        except (OSError, psutil.Error):
            physical, logical = None, None
    architecture = platform.machine() or None
    status: GPUStatus
    if operating_system == "Linux" and architecture == "x86_64":
        status, gpus = _gpu_inventory(Path("/sys/bus/pci/devices"), Path("/dev/dxg"))
    else:
        status, gpus = "unsupported", None
    metrics = (
        _query_nvidia() if gpus and any(gpu.vendor == "0x10de" for gpu in gpus) else {}
    )
    matched = {
        gpu.device_id: metrics[gpu.device_id]
        for gpu in (gpus or ())
        if gpu.device_id in metrics and gpu.vendor == "0x10de"
    }
    if gpus and matched:
        gpus = tuple(
            matched[gpu.device_id][0] if gpu.device_id in matched else gpu
            for gpu in gpus
        )
    memory_total, disk_total, snapshot = sample_resources(
        workspace,
        tuple(sample for _, sample in matched.values()) or None,
    )
    return DiscoveryReport(
        protocol_version="1",
        os=operating_system,
        architecture=architecture,
        hardware=HardwareInventory(
            protocol_version="1",
            cpu_model=model,
            logical_cores=logical,
            physical_cores=physical,
            memory_total_bytes=memory_total,
            workspace_total_bytes=disk_total,
            gpu_probe=status,
            gpus=gpus,
        ),
        snapshot=snapshot,
        runtimes=(
            RuntimeCapability(
                protocol_version="1",
                name="python",
                presence="present",
                version=platform.python_version(),
            ),
            _docker_cli((Path("/usr/local/bin"), Path("/usr/bin")))
            if operating_system == "Linux"
            else RuntimeCapability(
                protocol_version="1", name="docker-cli", presence="unknown"
            ),
        ),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workspace",
        type=Path,
        default=Path("."),
        help="filesystem path for disk capacity",
    )
    args = parser.parse_args()
    if platform.system() not in ("Linux", "Windows", "Darwin"):
        parser.error("local discovery supports Linux, Windows and macOS")
    print(discover(args.workspace).model_dump_json(indent=2))
