"""
Test fixtures.

Tests run only against the explicitly opted-in disposable local/CI services.
Run bash scripts/test_stack.sh prepare, then source its env mode in a subshell.
"""

from contextlib import asynccontextmanager
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import asyncio
import json
import uuid
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
import redis

def validate_test_targets(database_url, redis_url, mode, github_actions=None,
                          postgres_port="15432", redis_port="16379"):
    """Pure guard: no clients, DNS lookups, assertions or secret-bearing errors."""
    if mode not in {"local", "ci"} or (mode == "ci" and github_actions != "true"):
        raise ValueError("explicit local or GitHub Actions test opt-in required")
    ports = ("15432", "16379") if mode == "ci" else (postgres_port, redis_port)
    try:
        expected_ports = tuple(int(port) for port in ports)
        if any(port < 1024 or port > 65535 or port in {5432, 6379}
               for port in expected_ports) or len(set(expected_ports)) != 2:
            raise ValueError
        for value, scheme, path, port in zip(
            (database_url, redis_url), ("postgresql", "redis"),
            ("/modelmesh_test", "/1"), expected_ports,
        ):
            target = urlsplit(value)
            if (target.scheme != scheme or target.hostname not in {"localhost", "127.0.0.1", "::1"}
                    or target.port != port or target.path != path
                    or target.query or target.fragment or "?" in value or "#" in value
                    or any(character.isspace() for character in value)):
                raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise ValueError("refusing unsafe test database or Redis target") from None


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
TEST_REDIS_URL = os.getenv("TEST_REDIS_URL", "")
TEST_MODE = os.getenv("MODEL_MESH_TEST_MODE", "")


def _validate_targets():
    validate_test_targets(
        TEST_DATABASE_URL, TEST_REDIS_URL, TEST_MODE, os.getenv("GITHUB_ACTIONS"),
        os.getenv("TEST_POSTGRES_PORT", "15432"), os.getenv("TEST_REDIS_PORT", "16379"),
    )


# Reject before importing application modules or constructing any client.
_validate_targets()
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if TEST_MODE == "local":
    try:
        subprocess.run([shutil.which("bash") or "bash", "scripts/test_stack.sh", "status"], cwd=ROOT,
                       check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        raise RuntimeError("test stack ownership/readiness check failed; run the status helper") from None

# Set configuration before importing the application singletons.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["REDIS_URL"] = TEST_REDIS_URL
os.environ["JWT_SECRET"] = "modelmesh-tests-only-not-for-application-use"

_PROTO_OUTPUT = tempfile.TemporaryDirectory(prefix="modelmesh-test-proto-")
subprocess.run(
    [
        sys.executable,
        "-m",
        "grpc_tools.protoc",
        f"-I{ROOT}",
        f"--python_out={_PROTO_OUTPUT.name}",
        f"--grpc_python_out={_PROTO_OUTPUT.name}",
        os.path.join(ROOT, "inference.proto"),
    ],
    cwd=ROOT,
    check=True,
)

sys.path.insert(0, ROOT)
sys.path.insert(0, _PROTO_OUTPUT.name)
sys.path.insert(0, os.path.join(ROOT, "workers"))
sys.path.insert(0, os.path.join(ROOT, "gateway"))

from main import app  # noqa: E402
from db import database, redis as app_redis  # noqa: E402
import auth as _auth  # noqa: E402
import registry  # noqa: E402


# pytest-asyncio's session loop is shared by session fixtures and marked tests.


async def _snapshot(connection):
    return {table: {row["id"]: dict(row) for row in await connection.fetch_all(f"SELECT * FROM {table}")}
            for table in ("users", "api_keys", "models", "requests")}


def _check_initial_data(before):
    if (any(before[table] for table in ("users", "api_keys", "requests"))
            or {(row["name"], row["version"]) for row in before["models"].values()}
            != {("doc-ocr", "v1"), ("asr", "v1")} or len(before["models"]) != 2):
        raise RuntimeError("existing non-test data found; refusing test database mutation")


async def _remove_run_data(connection, before):
    """Delete only new, recognizable test IDs, and verify original seeds unchanged."""
    after = await _snapshot(connection)
    new = {table: set(after[table]) - set(before[table]) for table in before}
    for table in before:
        if any(after[table].get(key) != row for key, row in before[table].items()):
            raise RuntimeError("original test seed state changed; refusing cleanup")
    if (new["requests"]
            or any(not re.fullmatch(r"(?:test_|admin_|legacy-|user-)[0-9a-f]{8}@example\.com",
                                    after["users"][key]["email"]) for key in new["users"])
            or any(not re.fullmatch(r"test-ocr-[0-9a-f]{8}", after["models"][key]["name"])
                   for key in new["models"])
            or any(after["api_keys"][key]["user_id"] not in new["users"] for key in new["api_keys"])):
        raise RuntimeError("unexpected non-test data found; refusing cleanup")
    async with connection.transaction():
        for table in ("api_keys", "users", "models"):
            for key in new[table]:
                await connection.execute(f"DELETE FROM {table} WHERE id=:id", {"id": key})
        if await _snapshot(connection) != before:
            raise RuntimeError("test database cleanup did not preserve initial state")


@asynccontextmanager
async def isolated_database(connection):
    _validate_targets()
    await connection.connect()
    try:
        before = await _snapshot(connection)
        _check_initial_data(before)
        try:
            yield connection
        finally:
            await _remove_run_data(connection, before)
    finally:
        await connection.disconnect()


# ── DB + redis fixtures ───────────────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def db():
    async with isolated_database(database) as connection:
        yield connection


@pytest_asyncio.fixture(scope="session")
async def redis_client():
    _validate_targets()
    try:
        yield app_redis
    finally:
        await app_redis.aclose()


@pytest.fixture(autouse=True)
def _clean_redis():
    _validate_targets()
    client = redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    try:
        client.flushdb()
        yield
    finally:
        try:
            client.flushdb()
        finally:
            client.close()


# ── HTTP client ───────────────────────────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def client(db, redis_client):
    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
                yield c
    finally:
        # The lifespan closes its clients. Reopen solely for the parent fixture's
        # exact test-row cleanup, which then closes this connection itself.
        if not database.is_connected:
            await database.connect()


@pytest_asyncio.fixture(scope="session")
async def queue_fault_target():
    """Reuse owned fault Redis and restore its state on catchable teardown."""
    import redis.asyncio as async_redis
    local = TEST_MODE == "local"
    name = "modelmesh-p04-fault-redis" if local else "modelmesh-p04-fault-" + uuid.uuid4().hex[:12]

    def docker(*args):
        result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise RuntimeError(f"dedicated Redis fault-service command failed ({args[0]}, exit {result.returncode}); output withheld")
        return result.stdout.strip()

    # Only a successful exact-name listing can establish absence. Inspection or
    # daemon errors must never authorize creation/replacement of a container.
    found = docker("ps", "-aq", "--no-trunc", "--filter", f"name=^/{name}$").splitlines()
    if len(found) > 1:
        raise RuntimeError("ambiguous Redis fault container")
    created = not found
    if created:
        container_id = docker("run", "-d", "--pull", "never", "--name", name,
               "--label", "modelmesh.phase=P04", "--label", "modelmesh.purpose=queue-fault-test",
               "--memory", "64m", "--mount", "type=tmpfs,destination=/data",
               "-p", "127.0.0.1::6379", "redis:7-alpine", "redis-server",
               "--save", "", "--appendonly", "no", "--maxmemory", "8mb", "--maxmemory-policy", "noeviction")
    else:
        container_id = found[0]
    if re.fullmatch(r"[0-9a-f]{64}", container_id) is None:
        raise RuntimeError("invalid Redis fault container identity")
    client = None
    stop_on_exit = created and local
    try:
        item = json.loads(docker("inspect", container_id))[0]
        labels = item["Config"]["Labels"] or {}
        if (item["Id"] != container_id
                or labels.get("modelmesh.phase") != "P04"
                or labels.get("modelmesh.purpose") != "queue-fault-test"
                or item["HostConfig"]["Memory"] != 64 * 1024 * 1024
                or len(item["Mounts"]) != 1
                or item["Mounts"][0]["Type"] != "tmpfs"
                or item["Mounts"][0]["Destination"] != "/data"):
            raise RuntimeError("refusing non-owned Redis fault container")
        configured = item["HostConfig"]["PortBindings"]
        if (set(configured) != {"6379/tcp"} or len(configured["6379/tcp"]) != 1
                or configured["6379/tcp"][0]["HostIp"] != "127.0.0.1"):
            raise RuntimeError("fault Redis must have one loopback binding")
        if not item["State"]["Running"]:
            # Track intent before starting: even a lost start reply must attempt
            # restoration of this verified immutable ID, never a reused name.
            stop_on_exit = True
            docker("start", container_id)
            item = json.loads(docker("inspect", container_id))[0]
        binding = item["NetworkSettings"]["Ports"]["6379/tcp"]
        if len(binding) != 1 or binding[0]["HostIp"] != "127.0.0.1":
            raise RuntimeError("fault Redis must have one loopback binding")
        url = f"redis://127.0.0.1:{binding[0]['HostPort']}/0"
        client = async_redis.Redis.from_url(url, decode_responses=False)
        async with asyncio.timeout(15):
            while True:
                try:
                    await client.ping()
                    break
                except async_redis.ConnectionError:
                    await asyncio.sleep(0.05)
        if (await client.info("server"))["redis_version"].split(".")[0] != "7":
            raise RuntimeError("fault checks require Redis 7")
        yield client, url, container_id
    finally:
        try:
            if client is not None:
                await client.aclose()
        finally:
            # Nested finally preserves exception chaining and still attempts
            # Docker cleanup if client closure fails. SIGKILL cannot run this.
            if created and not local:
                docker("rm", "-f", container_id)
            elif stop_on_exit:
                docker("stop", container_id)


@pytest.fixture
def fault_redis(queue_fault_target):
    client, url, container_id = queue_fault_target
    result = subprocess.run(["docker", "inspect", container_id], capture_output=True, text=True, check=True)
    item = json.loads(result.stdout)[0]
    expected_port = str(urlsplit(url).port)
    if (item["Config"]["Labels"].get("modelmesh.purpose") != "queue-fault-test"
            or item["NetworkSettings"]["Ports"].get("6379/tcp") != [{"HostIp": "127.0.0.1", "HostPort": expected_port}]):
        raise RuntimeError("refusing Redis fault cleanup")
    with redis.Redis.from_url(url) as guard:
        guard.config_set("maxmemory", 8 * 1024 * 1024)
        guard.config_set("maxmemory-policy", "noeviction")
        guard.flushdb()
        try:
            yield client
        finally:
            guard.config_set("maxmemory", 8 * 1024 * 1024)
            guard.config_set("maxmemory-policy", "noeviction")
            guard.flushdb()



# ── seed a regular user + API key ─────────────────────────────────────────────
class _TestCredential(str):
    def __repr__(self):
        return "<disposable test credential redacted>"


@pytest_asyncio.fixture(scope="session")
async def regular_user(db):
    email = f"test_{secrets.token_hex(4)}@example.com"
    pw_hash = _auth.hash_password("testpass")
    row = await db.fetch_one(
        "INSERT INTO users (email, password_hash) VALUES (:e, :p) RETURNING id",
        {"e": email, "p": pw_hash},
    )
    return {"id": str(row["id"]), "email": email}


@pytest_asyncio.fixture(scope="session")
async def regular_key(db, regular_user) -> str:
    raw = await _auth.create_api_key(db, regular_user["id"], rate_limit_per_min=60, is_admin=False)
    return _TestCredential(raw)


@pytest_asyncio.fixture(scope="session")
async def admin_user(db):
    email = f"admin_{secrets.token_hex(4)}@example.com"
    pw_hash = _auth.hash_password("adminpass")
    row = await db.fetch_one(
        "INSERT INTO users (email, password_hash) VALUES (:e, :p) RETURNING id",
        {"e": email, "p": pw_hash},
    )
    return {"id": str(row["id"]), "email": email}


@pytest_asyncio.fixture(scope="session")
async def admin_key(db, admin_user) -> str:
    raw = await _auth.create_api_key(db, admin_user["id"], rate_limit_per_min=1000, is_admin=True)
    return _TestCredential(raw)


# ── fetch the seeded doc-ocr model id ────────────────────────────────────────
@pytest_asyncio.fixture(scope="session")
async def doc_ocr_model_id(db) -> str:
    row = await db.fetch_one(
        "SELECT id FROM models WHERE name = 'doc-ocr' AND version = 'v1'"
    )
    assert row, "doc-ocr model not seeded — run db/init.sql"
    return str(row["id"])


def auth_header(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}
