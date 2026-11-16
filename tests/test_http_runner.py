import importlib.util
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNNER = load_module("http_runner", "ci/http_integration.py")
BOOTSTRAP = load_module("http_bootstrap", "integration_tests/run.py")


def test_cleanup_removes_only_resources_created_by_session(monkeypatch):
    session = RUNNER.DockerSession("test-run")
    session.network = "network-created-by-test"
    calls = []

    def command(*args, **kwargs):
        calls.append(args)
        return "container-created-by-test"

    monkeypatch.setattr(session, "command", command)
    container = session.create("db", "postgres:test")
    session.close()
    assert container == "container-created-by-test"
    assert calls[0] == (
        "create", "--name", "test-run-db", "--label", "lab51.run=test-run",
        "--network", "network-created-by-test", "--network-alias", "db", "postgres:test",
    )
    assert calls[1:] == [
        ("rm", "--force", "--volumes", "container-created-by-test"),
        ("network", "rm", "network-created-by-test"),
    ]


def test_cleanup_attempts_remaining_resources_after_error(monkeypatch):
    session = RUNNER.DockerSession("test-run")
    session.containers = ["first", "second"]
    session.network = "owned-network"
    calls = []

    def command(*args):
        calls.append(args)
        if args[-1] == "second":
            raise RuntimeError("cleanup failure")

    monkeypatch.setattr(session, "command", command)
    with pytest.raises(RuntimeError, match="cleanup failure"):
        session.close()
    assert [call[-1] for call in calls] == ["second", "first", "owned-network"]


def test_failed_create_does_not_register_unowned_container(monkeypatch):
    session = RUNNER.DockerSession("test-run")
    session.network = "owned-network"

    def command(*args, **kwargs):
        raise RuntimeError("name already exists")

    monkeypatch.setattr(session, "command", command)
    with pytest.raises(RuntimeError):
        session.create("db", "postgres:test")
    assert session.containers == []


def test_failed_docker_command_is_not_silently_accepted(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="daemon failure"),
    )
    with pytest.raises(RuntimeError, match="daemon failure"):
        RUNNER.DockerSession("test-run").command("info")


def test_readiness_retries_probe_without_connecting_to_host(monkeypatch):
    session = RUNNER.DockerSession("test-run")
    calls = []

    def probe(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=int(len(calls) == 1))

    monkeypatch.setattr(subprocess, "run", probe)
    monkeypatch.setattr(RUNNER.time, "sleep", lambda _: None)
    session.wait("owned-container", "pg_isready", "-d", "lab51")
    assert calls == [["docker", "exec", "owned-container", "pg_isready", "-d", "lab51"]] * 2


def test_bootstrap_rejects_non_isolated_execution(monkeypatch):
    monkeypatch.delenv("LAB51_ISOLATED", raising=False)
    with pytest.raises(RuntimeError, match="efímero"):
        BOOTSTRAP.main()


def test_bootstrap_rejects_real_data_paths(monkeypatch):
    monkeypatch.setenv("LAB51_ISOLATED", "1")
    monkeypatch.setenv("PAPERLESS_DATA_DIR", "/existing/data")
    with pytest.raises(RuntimeError, match="/tmp/lab51"):
        BOOTSTRAP.main()


def test_existing_evidence_is_never_overwritten(tmp_path):
    args = SimpleNamespace(artifacts_dir=tmp_path, image="image:test", seed=51)
    with pytest.raises(FileExistsError):
        RUNNER.run(args)
