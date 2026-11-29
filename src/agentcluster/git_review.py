"""Prepare bounded review inputs from an operator's local Git checkout."""

import subprocess
import tempfile
from pathlib import Path

from agentcluster.protocol.v1 import DiffReviewInput
from agentcluster.review import MAX_INPUT


def read_git(repository: Path, *args: str) -> str:
    with tempfile.TemporaryFile() as stdout:
        subprocess.run(
            ["git", "-C", str(repository), *args], stdout=stdout, check=True, timeout=20
        )
        stdout.seek(0)
        output = stdout.read(MAX_INPUT + 1)
    if len(output) > MAX_INPUT:
        raise ValueError("Git review input exceeds 64 KiB")
    return output.decode()


def diff_source(
    repository: Path, base: str, head: str, criteria: str, contract: str
) -> str:
    if not criteria.strip():
        raise ValueError("acceptance criteria must not be empty")
    base_commit, head_commit = (
        read_git(
            repository, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}"
        ).strip()
        for ref in (base, head)
    )
    diff = read_git(
        repository,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--no-renames",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        base_commit,
        head_commit,
        "--",
    )
    if not diff:
        raise ValueError("expected a nonempty diff up to 64 KiB")
    return DiffReviewInput(
        base_commit=base_commit,
        head_commit=head_commit,
        acceptance_criteria=criteria,
        api_contract=contract,
        diff=diff,
    ).model_dump_json()
