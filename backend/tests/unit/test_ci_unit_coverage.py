"""Check the reporting job against the same raw artifact layout as GitHub."""

import os
from pathlib import Path
import subprocess

from coverage import CoverageData
import pytest


REPORT_SCRIPT = Path(__file__).resolve().parents[3] / "scripts/testing/report_ci_unit_coverage.sh"


@pytest.mark.parametrize("second_shard", ["valid", "missing", "corrupt", "below-threshold"])
def test_combined_coverage(tmp_path, second_shard):
    source = "src/example.py"
    (tmp_path / "src").mkdir()
    (tmp_path / source).write_text("a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n")
    reports = tmp_path / "reports"
    for index, lines in [(1, {1, 2}), (2, {3, 4})]:
        directory = reports / f"backend-unit-shard-{index}"
        directory.mkdir(parents=True)
        path = directory / f".coverage.{index}"
        if index == 2:
            if second_shard == "missing":
                continue
            if second_shard == "corrupt":
                path.write_bytes(b"invalid coverage database")
                continue
            if second_shard == "below-threshold":
                lines = {1}
        data = CoverageData(basename=str(path))
        data.add_lines({source: lines})
        data.write()

    result = subprocess.run(
        ["bash", str(REPORT_SCRIPT), str(reports), "2"],
        cwd=tmp_path,
        env={**os.environ, "COVERAGE_FILE": str(tmp_path / ".coverage")},
        text=True,
        capture_output=True,
    )
    if second_shard == "valid":
        assert result.returncode == 0, result.stdout + result.stderr
        merged = CoverageData(basename=str(tmp_path / ".coverage"))
        merged.read()
        assert set(merged.lines(source)) == {1, 2, 3, 4}
        assert (tmp_path / "coverage.xml").is_file()
        assert (tmp_path / "htmlcov/index.html").is_file()
    elif second_shard == "below-threshold":
        assert result.returncode == 2
        assert "less than fail-under=50" in result.stdout
    else:
        assert result.returncode != 0
        assert not (tmp_path / "coverage.xml").exists()
