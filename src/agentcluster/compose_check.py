"""Run unittest against a committed tree in a disposable Compose project."""

import argparse
import json
import os
import re
import subprocess
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4


def check(repository: Path, revision: str, image: str, timeout: int) -> None:
    if not re.fullmatch(r"[a-z0-9./:_-]+@sha256:[a-f0-9]{64}", image):
        raise ValueError("expected an image pinned by digest")
    if not 1 <= timeout <= 300:
        raise ValueError("timeout must be between 1 and 300 seconds")
    commit = subprocess.check_output(
        [
            "git",
            "-C",
            str(repository),
            "rev-parse",
            "--verify",
            "--end-of-options",
            revision + "^{commit}",
        ],
        text=True,
        timeout=10,
    ).strip()
    with TemporaryDirectory(prefix="agentcluster-") as directory:
        root = Path(directory)
        source = root / "source"
        source.mkdir()
        source.chmod(0o755)
        archive = root / "source.tar"
        with archive.open("wb") as stream:
            subprocess.run(
                ["git", "-C", str(repository), "archive", "--format=tar", commit],
                stdout=stream,
                check=True,
                timeout=30,
            )
        with tarfile.open(archive) as tree:
            files = tree.getmembers()
            if (
                len(files) > 10000
                or sum(file.size for file in files) > 32 * 1024 * 1024
            ):
                raise ValueError("committed tree exceeds workspace limits")
            tree.extractall(source, members=files, filter="data")
        definition = root / "compose.json"
        definition.write_text(
            json.dumps(
                {
                    "services": {
                        "check": {
                            "image": image,
                            "pull_policy": "never",
                            "entrypoint": [
                                "python3",
                                "-I",
                                "-B",
                                "-c",
                                "import unittest; suite = unittest.defaultTestLoader.discover('.'); "
                                "result = unittest.TextTestRunner().run(suite); "
                                "raise SystemExit(not (result.testsRun and result.wasSuccessful()))",
                            ],
                            "working_dir": "/workspace",
                            "user": "65534:65534",
                            "read_only": True,
                            "tmpfs": ["/tmp:rw,nosuid,noexec,size=32m,mode=1777"],
                            "network_mode": "none",
                            "cap_drop": ["ALL"],
                            "security_opt": ["no-new-privileges:true"],
                            "mem_limit": "256m",
                            "cpus": 1.0,
                            "pids_limit": 64,
                            "volumes": [
                                {
                                    "type": "bind",
                                    "source": str(source),
                                    "target": "/workspace",
                                    "read_only": True,
                                }
                            ],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        project = f"ac-check-{uuid4().hex}"
        compose = [
            "docker",
            "compose",
            "--project-name",
            project,
            "--project-directory",
            str(root),
            "-f",
            str(definition),
        ]
        env = dict(os.environ, COMPOSE_DISABLE_ENV_FILE="true")
        try:
            subprocess.run(
                compose + ["run", "--rm", "--name", project, "-T", "check"],
                env=env,
                stdin=subprocess.DEVNULL,
                check=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError):
            container = subprocess.check_output(
                ["docker", "container", "ls", "-aq", "--filter", f"name=^/{project}$"],
                env=env,
                timeout=10,
                text=True,
            ).strip()
            if container:
                subprocess.run(
                    ["docker", "container", "rm", "--force", container],
                    env=env,
                    check=True,
                    timeout=15,
                )
            raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path)
    parser.add_argument("--revision", default="HEAD")
    parser.add_argument("--image", required=True)
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()
    try:
        check(
            args.repository.resolve(strict=True),
            args.revision,
            args.image,
            args.timeout,
        )
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        parser.exit(1, f"Compose check failed ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
