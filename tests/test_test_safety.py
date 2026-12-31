"""Destructive test operations must fail closed, including under python -O."""

import os
import asyncio
import copy
import json
from pathlib import Path
import runpy
import subprocess
import sys
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

import conftest


POSTGRES = "postgresql://user:pass@127.0.0.1:15432/modelmesh_test"
REDIS = "redis://127.0.0.1:16379/1"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
@pytest.mark.parametrize("mode,actions", [("local", None), ("ci", "true")])
def test_accepts_explicit_loopback_test_targets(host, mode, actions):
    conftest.validate_test_targets(
        POSTGRES.replace("127.0.0.1", host),
        REDIS.replace("127.0.0.1", host),
        mode, actions,
    )


@pytest.mark.parametrize("database_url,redis_url,mode,actions", [
    (POSTGRES, REDIS, "", None),
    (POSTGRES, REDIS, "production", None),
    (POSTGRES, REDIS, "ci", None),
    (POSTGRES, REDIS, "ci", "false"),
    (POSTGRES.replace("127.0.0.1", "db.example.com"), REDIS, "local", None),
    (POSTGRES, REDIS.replace("127.0.0.1", "redis.example.com"), "local", None),
    (POSTGRES.replace("127.0.0.1", "localhost.evil"), REDIS, "local", None),
    (POSTGRES, REDIS.replace("127.0.0.1", "127.0.0.2"), "local", None),
    (POSTGRES.replace(":15432", ""), REDIS, "local", None),
    (POSTGRES, REDIS.replace(":16379", ""), "local", None),
    (POSTGRES.replace(":15432", ":5432"), REDIS, "local", None),
    (POSTGRES, REDIS.replace(":16379", ":6379"), "local", None),
    (POSTGRES.replace("modelmesh_test", "modelmesh"), REDIS, "local", None),
    (POSTGRES.replace("modelmesh_test", "other_modelmesh_test"), REDIS, "local", None),
    (POSTGRES.replace("modelmesh_test", "modelmesh_test/"), REDIS, "local", None),
    (POSTGRES, REDIS[:-1] + "0", "local", None),
    (POSTGRES, REDIS + "/", "local", None),
    (POSTGRES, REDIS[:-1] + "01", "local", None),
    (POSTGRES, REDIS + "?db=0", "local", None),
    (POSTGRES, REDIS + "?db=1", "local", None),
    (POSTGRES + "?host=remote", REDIS, "local", None),
    (POSTGRES + "#test", REDIS, "local", None),
    (POSTGRES, REDIS + "#test", "local", None),
    (POSTGRES.replace("postgresql:", "mysql:"), REDIS, "local", None),
    (POSTGRES, REDIS.replace("redis:", "http:"), "local", None),
    (POSTGRES.replace("15432", "invalid"), REDIS, "local", None),
], ids=lambda _: "target")
def test_rejects_unsafe_targets(database_url, redis_url, mode, actions):
    with pytest.raises(ValueError, match="test"):
        conftest.validate_test_targets(database_url, redis_url, mode, actions)


def test_parameterized_local_ports_are_explicit_and_separate():
    conftest.validate_test_targets(
        POSTGRES.replace("15432", "25432"), REDIS.replace("16379", "26379"),
        "local", None, "25432", "26379",
    )
    with pytest.raises(ValueError):
        conftest.validate_test_targets(POSTGRES, REDIS, "local", None, "5432", "6379")
    with pytest.raises(ValueError):
        conftest.validate_test_targets(
            POSTGRES.replace("15432", "25432"), REDIS, "ci", "true", "25432",
        )


def test_rejection_precedes_all_connectors(monkeypatch):
    import databases
    import redis
    import redis.asyncio

    connectors = [MagicMock(side_effect=AssertionError("connector reached")) for _ in range(4)]
    monkeypatch.setattr(databases, "Database", connectors[0])
    monkeypatch.setattr(redis.Redis, "from_url", connectors[1])
    monkeypatch.setattr(redis.asyncio, "from_url", connectors[2])
    monkeypatch.setattr(subprocess, "run", connectors[3])
    monkeypatch.setenv("TEST_DATABASE_URL", POSTGRES)
    monkeypatch.setenv("TEST_REDIS_URL", REDIS + "?db=0")
    monkeypatch.setenv("MODEL_MESH_TEST_MODE", "local")
    with pytest.raises(ValueError, match="test"):
        runpy.run_path(str(Path(conftest.__file__)))
    for connector in connectors:
        connector.assert_not_called()


def test_optimized_python_rejects_before_connectors():
    code = """
import databases, redis, redis.asyncio, runpy, subprocess, sys
def forbidden(*args, **kwargs):
    raise RuntimeError('connector reached')
databases.Database = forbidden
redis.Redis.from_url = forbidden
redis.asyncio.from_url = forbidden
subprocess.run = forbidden
try:
    runpy.run_path('tests/conftest.py')
except ValueError:
    sys.exit(0)
sys.exit('unsafe target accepted')
"""
    environment = dict(os.environ, TEST_DATABASE_URL=POSTGRES,
                       TEST_REDIS_URL=REDIS + "?db=0", MODEL_MESH_TEST_MODE="local")
    result = subprocess.run([sys.executable, "-O", "-c", code], env=environment,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio(scope="session")
async def test_cleanup_and_disconnect_after_early_exception(monkeypatch):
    before = {"users": {}, "api_keys": {}, "requests": {}, "models": {
        "ocr": {"name": "doc-ocr", "version": "v1"},
        "asr": {"name": "asr", "version": "v1"},
    }}
    after = dict(before, users={"new": {"email": "test_deadbeef@example.com"}})
    monkeypatch.setattr(conftest, "_snapshot", AsyncMock(side_effect=[before, after, before]))
    connection = MagicMock(connect=AsyncMock(), disconnect=AsyncMock(), execute=AsyncMock())

    @asynccontextmanager
    async def transaction():
        yield

    connection.transaction = transaction
    with pytest.raises(RuntimeError, match="injected"):
        async with conftest.isolated_database(connection):
            raise RuntimeError("injected")
    connection.execute.assert_awaited_once_with("DELETE FROM users WHERE id=:id", {"id": "new"})
    connection.disconnect.assert_awaited_once()


@pytest.mark.asyncio(scope="session")
async def test_existing_data_is_refused_and_preserved(monkeypatch):
    before = {"users": {"existing": {}}, "api_keys": {}, "models": {}, "requests": {}}
    monkeypatch.setattr(conftest, "_snapshot", AsyncMock(return_value=before))
    connection = MagicMock(connect=AsyncMock(), disconnect=AsyncMock(), execute=AsyncMock())
    with pytest.raises(RuntimeError, match="non-test|existing"):
        async with conftest.isolated_database(connection):
            pytest.fail("existing data accepted")
    connection.execute.assert_not_called()
    connection.disconnect.assert_awaited_once()


@pytest.mark.parametrize("state", ["unexpected-user", "changed-seed"])
@pytest.mark.asyncio(scope="session")
async def test_cleanup_refuses_unexpected_data_without_deleting(monkeypatch, state):
    before = {"users": {}, "api_keys": {}, "models": {"seed": {"status": "active"}}, "requests": {}}
    after = dict(before)
    if state == "unexpected-user":
        after["users"] = {"new": {"email": "someone@example.com"}}
    else:
        after["models"] = {"seed": {"status": "disabled"}}
    monkeypatch.setattr(conftest, "_snapshot", AsyncMock(return_value=after))
    connection = MagicMock(execute=AsyncMock())
    with pytest.raises(RuntimeError, match="non-test|seed"):
        await conftest._remove_run_data(connection, before)
    connection.execute.assert_not_called()


@pytest.fixture
def fault_lifecycle(monkeypatch):
    """Docker decision tests never operate on real containers."""
    import redis.asyncio

    def setup(*, exists=True, running=False, mode="local", unowned=False,
              failure=None, close_failure=False, redis_failure=None, unsafe=None):
        identity = "a" * 64
        state = {"exists": exists, "running": running, "calls": []}
        client = MagicMock(ping=AsyncMock(), info=AsyncMock(return_value={"redis_version": "7.4.12"}),
                           aclose=AsyncMock())
        if redis_failure == "connection":
            client.ping.side_effect = redis.asyncio.ConnectionError("injected connection failure")
        elif redis_failure == "timeout":
            client.ping.side_effect = TimeoutError("injected readiness timeout")
        elif redis_failure == "version":
            client.info.return_value = {"redis_version": "6.2.0"}
        if close_failure:
            client.aclose.side_effect = RuntimeError("injected client close failure")

        def item():
            value = {"Id": identity, "Config": {"Image": "redis:7-alpine", "Labels": {
                "modelmesh.phase": "other" if unowned else "P04",
                "modelmesh.purpose": "queue-fault-test"}},
                "HostConfig": {"Memory": 64 * 1024 * 1024,
                               "PortBindings": {"6379/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}]}},
                "Mounts": [{"Type": "tmpfs", "Destination": "/data"}],
                "State": {"Running": state["running"]},
                "NetworkSettings": {"Ports": {"6379/tcp": [{"HostIp": "127.0.0.1", "HostPort": "25479"}]}}}
            if unsafe == "memory":
                value["HostConfig"]["Memory"] = 0
            elif unsafe == "storage":
                value["Mounts"][0]["Type"] = "volume"
            elif unsafe == "binding":
                value["HostConfig"]["PortBindings"]["6379/tcp"][0]["HostIp"] = "0.0.0.0"
            return value

        def docker(arguments, **kwargs):
            assert arguments[0] == "docker"
            args = arguments[1:]
            state["calls"].append(args)
            operation = args[0]
            if operation == failure or (failure == "inspect-after-start" and operation == "inspect" and state["running"]):
                return subprocess.CompletedProcess(arguments, 1, "", "injected Docker failure")
            if operation == "ps":
                output = identity if state["exists"] else ""
            elif operation == "inspect":
                if not state["exists"]:
                    return subprocess.CompletedProcess(arguments, 1, "", "No such object")
                output = json.dumps([copy.deepcopy(item())])
            elif operation == "run":
                assert not state["exists"], "must not replace an existing container"
                state.update(exists=True, running=True)
                output = identity
            else:
                assert args[-1] == identity, "lifecycle operations require the immutable ID"
                if operation == "start":
                    state["running"] = True
                elif operation == "stop":
                    state["running"] = False
                elif operation == "rm":
                    state.update(exists=False, running=False)
                else:
                    pytest.fail("unexpected Docker operation")
                output = identity
            return subprocess.CompletedProcess(arguments, 0, output, "")

        monkeypatch.setattr(conftest, "TEST_MODE", mode)
        monkeypatch.setattr(subprocess, "run", docker)
        factory = MagicMock(return_value=client)
        if redis_failure == "factory":
            factory.side_effect = RuntimeError("injected Redis client construction failure")
        monkeypatch.setattr(redis.asyncio.Redis, "from_url", factory)
        if redis_failure == "connection":
            # Exercise the connection-error retry branch without a 15-second wait.
            monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=TimeoutError("injected readiness timeout")))
        manager = asynccontextmanager(conftest.queue_fault_target.__wrapped__)
        return state, client, manager, identity

    return setup


@pytest.mark.parametrize("exists,running,mode,final_exists,final_running,actions", [
    (True, False, "local", True, False, ["start", "stop"]),
    (True, True, "local", True, True, []),
    (False, False, "local", True, False, ["run", "stop"]),
    (False, False, "ci", False, False, ["run", "rm"]),
    (True, False, "ci", True, False, ["start", "stop"]),
    (True, True, "ci", True, True, []),
])
@pytest.mark.asyncio(scope="session")
async def test_fault_container_restores_prior_state(fault_lifecycle, exists, running, mode,
                                                   final_exists, final_running, actions):
    state, client, manager, identity = fault_lifecycle(exists=exists, running=running, mode=mode)
    async with manager() as (actual_client, url, container_id):
        assert actual_client is client and container_id == identity
        assert url == "redis://127.0.0.1:25479/0" and state["running"]
    assert (state["exists"], state["running"]) == (final_exists, final_running)
    assert [args[0] for args in state["calls"] if args[0] in {"start", "stop", "run", "rm"}] == actions
    client.aclose.assert_awaited_once()
    if not exists:
        command = next(args for args in state["calls"] if args[0] == "run")
        assert command[command.index("--pull") + 1] == "never"
        assert command[command.index("--memory") + 1] == "64m"
        assert command[command.index("--mount") + 1] == "type=tmpfs,destination=/data"
        assert command[command.index("-p") + 1] == "127.0.0.1::6379"
        if mode == "local":
            async with manager() as (_, _, reused_id):
                assert reused_id == identity
            assert sum(args[0] == "run" for args in state["calls"]) == 1
            assert state["exists"] and not state["running"]


@pytest.mark.asyncio(scope="session")
async def test_fault_container_refuses_unowned_without_mutation(fault_lifecycle):
    state, client, manager, _ = fault_lifecycle(unowned=True)
    with pytest.raises(RuntimeError, match="non-owned"):
        async with manager():
            pytest.fail("unowned container accepted")
    assert not state["running"]
    assert all(args[0] not in {"run", "start", "stop", "rm"} for args in state["calls"])
    client.ping.assert_not_awaited()


@pytest.mark.parametrize("failure", ["factory", "connection", "timeout", "version"])
@pytest.mark.asyncio(scope="session")
async def test_fault_container_setup_failure_restores_state(fault_lifecycle, failure):
    state, client, manager, _ = fault_lifecycle(redis_failure=failure)
    with pytest.raises((RuntimeError, TimeoutError)):
        async with manager():
            pytest.fail("failed setup accepted")
    assert state["exists"] and not state["running"]
    assert [args[0] for args in state["calls"] if args[0] in {"start", "stop"}] == ["start", "stop"]
    if failure != "factory":
        client.aclose.assert_awaited_once()


@pytest.mark.asyncio(scope="session")
async def test_fault_container_body_failure_restores_state(fault_lifecycle):
    state, client, manager, _ = fault_lifecycle()
    with pytest.raises(ValueError, match="injected body failure"):
        async with manager():
            raise ValueError("injected body failure")
    assert state["exists"] and not state["running"]
    client.aclose.assert_awaited_once()


@pytest.mark.asyncio(scope="session")
async def test_fault_client_close_failure_still_restores_container(fault_lifecycle):
    state, _, manager, _ = fault_lifecycle(close_failure=True)
    with pytest.raises(RuntimeError, match="injected client close failure"):
        async with manager():
            pass
    assert state["exists"] and not state["running"]
    assert state["calls"][-1][0] == "stop"


@pytest.mark.parametrize("mode,exists,operation", [("local", True, "stop"), ("ci", False, "rm")])
@pytest.mark.asyncio(scope="session")
async def test_fault_container_cleanup_failure_is_surfaced(fault_lifecycle, mode, exists, operation):
    state, client, manager, identity = fault_lifecycle(mode=mode, exists=exists, failure=operation)
    with pytest.raises(RuntimeError, match="fault-service command failed"):
        async with manager():
            pass
    assert state["calls"][-1][0] == operation and state["calls"][-1][-1] == identity
    client.aclose.assert_awaited_once()


@pytest.mark.parametrize("operation", ["ps", "inspect"])
@pytest.mark.asyncio(scope="session")
async def test_fault_docker_inspection_failure_never_creates(fault_lifecycle, operation):
    state, _, manager, _ = fault_lifecycle(failure=operation)
    with pytest.raises(RuntimeError, match="fault-service command failed"):
        async with manager():
            pytest.fail("failed Docker inspection accepted")
    assert all(args[0] not in {"run", "start", "stop", "rm"} for args in state["calls"])


@pytest.mark.parametrize("unsafe", ["memory", "storage", "binding"])
@pytest.mark.asyncio(scope="session")
async def test_fault_container_isolation_checked_before_start(fault_lifecycle, unsafe):
    state, _, manager, _ = fault_lifecycle(unsafe=unsafe)
    with pytest.raises(RuntimeError, match="non-owned|loopback"):
        async with manager():
            pytest.fail("unsafe container accepted")
    assert all(args[0] not in {"run", "start", "stop", "rm"} for args in state["calls"])


@pytest.mark.asyncio(scope="session")
async def test_fault_post_start_inspection_failure_restores_state(fault_lifecycle):
    state, _, manager, _ = fault_lifecycle(failure="inspect-after-start")
    with pytest.raises(RuntimeError, match="fault-service command failed"):
        async with manager():
            pytest.fail("inspection failure accepted")
    assert state["exists"] and not state["running"]
    assert state["calls"][-1][0] == "stop"


@pytest.mark.asyncio(scope="session")
async def test_fault_cleanup_errors_preserve_body_and_close_context(fault_lifecycle):
    state, client, manager, _ = fault_lifecycle(failure="stop", close_failure=True)
    with pytest.raises(RuntimeError, match="fault-service command failed") as caught:
        async with manager():
            raise ValueError("injected body failure")
    assert str(caught.value.__context__) == "injected client close failure"
    assert str(caught.value.__context__.__context__) == "injected body failure"
    assert state["calls"][-1][0] == "stop"
    client.aclose.assert_awaited_once()
