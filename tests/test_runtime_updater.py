import io
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/update-runtime.py"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux runtime updater")
@pytest.mark.parametrize("unsafe", [False, True])
def test_runtime_unpack_checks_archive_contents(tmp_path: Path, unsafe: bool) -> None:
    archive = tmp_path / "runtime.tar.gz"
    output = tmp_path / "output"
    output.mkdir()
    with tarfile.open(archive, "w:gz") as tar:
        interpreter = tarfile.TarInfo("python/bin/python3")
        interpreter.mode = 0o755
        interpreter.size = 1
        tar.addfile(interpreter, io.BytesIO(b"x"))
        package = tarfile.TarInfo("packages/agentcluster")
        package.type = tarfile.DIRTYPE
        tar.addfile(package)
        if unsafe:
            link = tarfile.TarInfo("packages/escape")
            link.type = tarfile.SYMTYPE
            link.linkname = "../../escaped"
            tar.addfile(link)
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--extract", str(archive), str(output)],
        check=False,
        capture_output=True,
        text=True,
    )
    if unsafe:
        assert result.returncode != 0 and "outside the destination" in result.stderr
        assert not (output / "packages/escape").is_symlink()
    else:
        assert result.returncode == 0, result.stderr
        assert (output / "python/bin/python3").is_file()
        assert (output / "packages/agentcluster").is_dir()
