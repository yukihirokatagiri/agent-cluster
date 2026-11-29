#!/usr/bin/python3 -I
"""Install a runtime archive from stdin and activate the local AgentCluster services."""

from __future__ import annotations

import fcntl
import hashlib
import os
import pwd
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO

BASE = Path("/opt/agentcluster")
CONTROLLER = Path("/etc/agentcluster-controller")
AGENT_UNIT = "agentcluster-agent.service"
MAX_ARCHIVE = 128 * 1024 * 1024
MAX_EXPANDED = 512 * 1024 * 1024
MAX_MEMBERS = 25_000
RUN_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}


def command(*args: str, timeout: int = 120, stdout: int | None = None) -> None:
    subprocess.run(
        args,
        cwd="/",
        env=RUN_ENV,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        check=True,
        timeout=timeout,
    )


def read_archive(source: BinaryIO, destination: Path) -> str:
    digest = hashlib.sha256()
    size = 0
    with destination.open("xb") as file:
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_ARCHIVE:
                raise ValueError("runtime archive exceeds the upload limit")
            digest.update(chunk)
            file.write(chunk)
    if not size:
        raise ValueError("a runtime archive must be provided on stdin")
    return digest.hexdigest()


def extract_runtime(archive: Path, output: Path) -> None:
    seen: set[str] = set()
    size = 0
    with tarfile.open(archive, "r|gz") as tar:
        for member in tar:
            path = PurePosixPath(member.name)
            if (
                len(seen) >= MAX_MEMBERS
                or len(member.name) > 512
                or path.parts[:1] not in (("python",), ("packages",))
                or ".." in path.parts
                or not (member.isfile() or member.isdir() or member.issym())
                or member.name in seen
                or re.search(r"[\x00-\x1f\x7f\\]", member.name + member.linkname)
            ):
                raise ValueError("invalid or duplicate runtime archive entry")
            seen.add(member.name)
            size += member.size
            if size > MAX_EXPANDED or len(member.linkname) > 512:
                raise ValueError("runtime archive exceeds the extraction limit")
            tar.extract(member, output, filter="data")
    for directory, _, _ in os.walk(output, followlinks=False):
        Path(directory).chmod(0o755)
    interpreter = output / "python/bin/python3"
    package = output / "packages/agentcluster"
    if not (
        interpreter.is_file() and os.access(interpreter, os.X_OK) and package.is_dir()
    ):
        raise ValueError("runtime archive is missing Python or AgentCluster")


def install_release() -> Path:
    releases = BASE / "releases"
    extractor = pwd.getpwnam("agentcluster-unpack")
    with tempfile.TemporaryDirectory(prefix=".update-", dir=releases) as temp:
        pending = Path(temp)
        archive = pending / "runtime.tar.gz"
        digest = read_archive(sys.stdin.buffer, archive)
        release = releases / digest
        if release.exists():
            if (release / ".installed").read_text().strip() != digest:
                raise ValueError("existing release is incomplete")
            return release
        output = pending / "extracted"
        output.mkdir(mode=0o700)
        os.chown(output, extractor.pw_uid, extractor.pw_gid)
        pending.chmod(0o711)
        archive.chmod(0o644)
        command(
            "/usr/sbin/runuser",
            "-u",
            extractor.pw_name,
            "--",
            "/usr/bin/python3",
            "-I",
            str(Path(__file__).absolute()),
            "--extract",
            str(archive),
            str(output),
        )
        command("/usr/bin/chown", "-hR", "root:root", str(output))
        (output / ".installed").write_text(digest + "\n")
        output.chmod(0o755)
        output.rename(release)
    return release


def replace_link(path: Path, target: Path) -> None:
    with tempfile.TemporaryDirectory(prefix=".link-", dir=path.parent) as temp:
        link = Path(temp) / "runtime"
        link.symlink_to(target)
        link.replace(path)


def replace_env(path: Path, content: str) -> None:
    with tempfile.TemporaryDirectory(prefix=".env-", dir=path.parent) as temp:
        replacement = Path(temp) / "settings"
        replacement.write_text(content)
        replacement.chmod(0o600)
        replacement.replace(path)


def update_controller(release: Path) -> None:
    if not (CONTROLLER / "compose.yaml").is_file():
        return
    env_path = CONTROLLER / ".env"
    previous = env_path.read_text()
    updated, replaced = re.subn(
        r"(?m)^AC_RUNTIME=.*$", f"AC_RUNTIME={release}", previous
    )
    if replaced != 1:
        raise ValueError("expected exactly one Controller runtime setting")
    if (
        updated == previous
        and (BASE / "current-controller-runtime").resolve(strict=True) == release
    ):
        return
    compose = ("/usr/bin/docker", "compose", "--project-directory", str(CONTROLLER))
    backup_dir = Path("/var/backups/agentcluster")
    with tempfile.NamedTemporaryFile(
        prefix="runtime-", suffix=".partial", dir=backup_dir
    ) as dump:
        command(
            *compose,
            "exec",
            "-T",
            "db",
            "pg_dump",
            "-U",
            "postgres",
            "-Fc",
            "agentcluster",
            timeout=240,
            stdout=dump.fileno(),
        )
        if not os.fstat(dump.fileno()).st_size:
            raise ValueError("database backup is empty")
        backup = Path(dump.name).with_suffix(".dump")
        os.link(dump.name, backup)
    replace_env(env_path, updated)
    try:
        command(
            *compose,
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            "90",
            "--no-deps",
            "controller",
        )
    except (OSError, subprocess.SubprocessError):
        replace_env(env_path, previous)
        command(
            *compose,
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            "90",
            "--no-deps",
            "controller",
        )
        raise
    replace_link(BASE / "current-controller-runtime", release)


def deploy() -> None:
    os.umask(0o077)
    with (BASE / ".runtime-update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        release = install_release()
        agent_link = BASE / "current-agent-runtime"
        old_agent = agent_link.resolve(strict=True)
        if old_agent == release:
            update_controller(release)
            print(f"AgentCluster runtime already active: {release.name}")
            return
        replace_link(agent_link, release)
        try:
            command("/usr/bin/systemctl", "restart", AGENT_UNIT)
            command("/usr/bin/systemctl", "is-active", "--quiet", AGENT_UNIT)
            update_controller(release)
        except (OSError, ValueError, subprocess.SubprocessError):
            replace_link(agent_link, old_agent)
            command("/usr/bin/systemctl", "restart", AGENT_UNIT)
            raise
        print(f"AgentCluster runtime active: {release.name}")


if __name__ == "__main__":
    if os.geteuid() == 0 and len(sys.argv) == 1:
        deploy()
    elif os.geteuid() != 0 and len(sys.argv) == 4 and sys.argv[1] == "--extract":
        extract_runtime(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        sys.exit("expected the authorized runtime update command without arguments")
