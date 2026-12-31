"""Zero-mock tests for cross-silo CoChem-TORQ CLI discovery in topos doctor (sys-1129-6700)."""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@contextlib.contextmanager
def _scoped_env(**updates: str | None):
    previous = {key: os.environ.get(key) for key in updates}
    for key, value in updates.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextlib.contextmanager
def _scoped_sys_path(entry: str):
    previous = list(sys.path)
    sys.path.insert(0, entry)
    try:
        yield
    finally:
        sys.path[:] = previous


@pytest.fixture
def base_source():
    root = Path(os.environ.get("COCHEM_BASE_ROOT", Path(__file__).resolve().parents[3] / "CoChem-BASE"))
    if not (root / "src/cochem_base/core_engine/execution_authority.py").is_file():
        if os.environ.get("TOPOS_REQUIRE_BASE") == "1":
            pytest.fail("Mandatory BASE acceptance requires the actual CoChem-BASE source installation")
        pytest.skip("Requires the mandatory CoChem-BASE installation with execution_authority")
    with _scoped_env(COCHEM_BASE_ROOT=str(root)), _scoped_sys_path(str(root / "src")):
        yield root


def _require_separate_torq_environment() -> None:
    """TOPOS's interpreter must lack TORQ, as in BASE's isolated module layout."""
    import importlib.metadata

    try:
        importlib.metadata.distribution("CoChem-TORQ")
    except importlib.metadata.PackageNotFoundError:
        return
    pytest.skip(
        "CoChem-TORQ is installed in this interpreter; the isolated-module "
        "precondition cannot be constructed without patching discovery"
    )


def _console_script(directory: Path, command: str) -> Path:
    """Write a real executable console script, as BASE exposes for each module."""
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        script = directory / f"{command}.cmd"
        script.write_text("@echo off\r\necho CoChem-TORQ console script\r\n", encoding="utf-8")
    else:
        script = directory / command
        script.write_text("#!/bin/sh\necho CoChem-TORQ console script\n", encoding="utf-8")
        script.chmod(0o755)
    completed = subprocess.run([str(script)], capture_output=True, text=True, timeout=30, check=True)
    assert "CoChem-TORQ console script" in completed.stdout
    return script


def _doctor(capsys) -> tuple[int, dict]:
    from topos.cli import main

    capsys.readouterr()
    code = main(["doctor"])
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("resolution", ["path", "artifact-bin"])
def test_doctor_accepts_torq_console_script_from_separate_module_environment(
    base_source, tmp_path, capsys, resolution
):
    _require_separate_torq_environment()
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    if resolution == "path":
        script = _console_script(tmp_path / "path-bin", "cochem-torq")
        environment = {"PATH": str(script.parent), "COCHEM_ARTIFACT_DIR": None}
    else:
        script = _console_script(tmp_path / "artifacts" / "bin", "cochem-torq")
        environment = {"PATH": str(empty), "COCHEM_ARTIFACT_DIR": str(tmp_path / "artifacts")}
    with _scoped_env(COCHEM_TORQ_ROOT=None, COCHEM_TORQ_SIDECAR=None, **environment):
        code, report = _doctor(capsys)
    torq = report["components"]["CoChem-TORQ"]
    assert code == 0, report["problems"]
    assert report["available"] and not report["problems"]
    assert torq["available"] and torq["kind"] == "cli-executable"
    assert torq["resolution"] == resolution and torq["command"] == "cochem-torq"
    assert Path(torq["executable"]) == script.absolute()
    assert torq["distribution_in_current_environment"] is False and torq["consumer_ready"] is False


def test_doctor_reports_torq_missing_without_distribution_or_executable(base_source, tmp_path, capsys):
    _require_separate_torq_environment()
    path_dir, artifacts = tmp_path / "path-bin", tmp_path / "artifacts"
    (artifacts / "bin").mkdir(parents=True)
    path_dir.mkdir()
    (path_dir / "cochem-torq").write_text("not an executable\n", encoding="utf-8")
    (artifacts / "bin" / "torq").write_text("not an executable\n", encoding="utf-8")
    with _scoped_env(
        COCHEM_TORQ_ROOT=None,
        COCHEM_TORQ_SIDECAR=None,
        PATH=str(path_dir),
        COCHEM_ARTIFACT_DIR=str(artifacts),
    ):
        code, report = _doctor(capsys)
    assert code == 3
    assert not report["available"]
    assert report["components"]["CoChem-TORQ"] == {"available": False}
    assert any(
        problem.startswith("CoChem-TORQ is not installed") and "cochem-torq or torq" in problem
        for problem in report["problems"]
    )
