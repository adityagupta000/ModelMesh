#!/usr/bin/env bash
# Run from the repository root; source env only inside an isolated test subshell.

if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
  if [[ "${1:-}" != env ]]; then
    echo 'Only env mode may be sourced' >&2
    return 1
  fi
  bash "${BASH_SOURCE[0]}" status >/dev/null || return 1
  export TEST_POSTGRES_PORT="${TEST_POSTGRES_PORT:-15432}"
  export TEST_REDIS_PORT="${TEST_REDIS_PORT:-16379}"
  export TEST_DATABASE_URL="postgresql://user:pass@127.0.0.1:${TEST_POSTGRES_PORT}/modelmesh_test"
  export TEST_REDIS_URL="redis://127.0.0.1:${TEST_REDIS_PORT}/1"
  export MODEL_MESH_TEST_MODE=local
  export JWT_SECRET=modelmesh-tests-only-not-for-application-use
  export POSTGRES_PASSWORD=pass
  export COMPOSE_DISABLE_ENV_FILE=1
  return 0
fi

(
  set -euo pipefail
  export MSYS_NO_PATHCONV=1
  [[ -f inference.proto && -f db/init.sql && -f docker-compose.test.yml ]] || {
    echo 'Run from the repository root' >&2; exit 1;
  }
  mode="${1:-}"
  [[ "$mode" == prepare || "$mode" == status ]] || {
    echo 'Usage: bash scripts/test_stack.sh prepare|status; source scripts/test_stack.sh env' >&2
    exit 1
  }
  export TEST_POSTGRES_PORT="${TEST_POSTGRES_PORT:-15432}"
  export TEST_REDIS_PORT="${TEST_REDIS_PORT:-16379}"
  # Interpolation for unselected application services uses disposable values only.
  export JWT_SECRET=modelmesh-tests-only-not-for-application-use
  # Preserve the existing disposable test role; ignore the operator's .env.
  export POSTGRES_PASSWORD=pass
  export COMPOSE_DISABLE_ENV_FILE=1
  compose=(docker compose -p modelmesh-tests -f docker-compose.yml -f docker-compose.test.yml)

  verify() {
    python - "$1" <<'PY'
import json
import os
import subprocess
import sys

def run(*args):
    return subprocess.check_output(args, text=True).strip()

def require(condition):
    if not condition:
        sys.exit('Refusing mismatched/shared test stack; inspect project labels, ports and volumes')

endpoint = os.environ.get('DOCKER_HOST') or run(
    'docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}')
require(endpoint.startswith(('unix://', 'npipe://')))
compose = ['docker', 'compose', '-p', 'modelmesh-tests', '-f', 'docker-compose.yml',
           '-f', 'docker-compose.test.yml']
config = json.loads(run(*compose, 'config', '--format', 'json'))
require(config['name'] == 'modelmesh-tests')
ports = [os.environ['TEST_POSTGRES_PORT'], os.environ['TEST_REDIS_PORT']]
require(all(p.isdecimal() and 1024 <= int(p) <= 65535 and int(p) not in (5432, 6379)
            for p in ports) and len(set(ports)) == 2)
known_ids = set()
volumes = set(run('docker', 'volume', 'ls', '-q').split())
for service, port, target, image, volume in [
    ('postgres', ports[0], 5432, 'postgres:16', 'pgdata'),
    ('redis', ports[1], 6379, 'redis:7-alpine', 'redisdata'),
]:
    spec = config['services'][service]
    require(spec['image'] == image)
    bindings = spec.get('ports', [])
    require(len(bindings) == 1 and bindings[0].get('host_ip') == '127.0.0.1'
            and str(bindings[0]['published']) == port and bindings[0]['target'] == target)
    require(spec.get('healthcheck') and not spec['healthcheck'].get('disable'))
    if service == 'postgres':
        environment = spec['environment']
        require(all(environment.get(k) == v for k, v in {
            'POSTGRES_USER': 'user', 'POSTGRES_PASSWORD': 'pass', 'POSTGRES_DB': 'modelmesh'
        }.items()))
    volume_name = config['volumes'][volume]['name']
    require(volume_name == 'modelmesh-tests_' + volume)
    data_target = '/var/lib/postgresql/data' if service == 'postgres' else '/data'
    mounts = [m for m in spec.get('volumes', []) if m['target'] == data_target]
    require(len(mounts) == 1 and mounts[0]['type'] == 'volume' and mounts[0]['source'] == volume)
    ids = run(*compose, 'ps', '-a', '-q', service).split()
    require(len(ids) <= 1 and (ids or sys.argv[1] != 'ready'))
    if volume_name in volumes:
        volume_info = json.loads(run('docker', 'volume', 'inspect', volume_name))[0]
        require(volume_info.get('Labels', {}).get('com.docker.compose.project') == 'modelmesh-tests')
        attached = run('docker', 'ps', '-a', '--no-trunc', '-q', '--filter', 'volume=' + volume_name).split()
        require(set(attached) == set(ids))
    if not ids:
        continue
    item = json.loads(run('docker', 'inspect', ids[0]))[0]
    known_ids.add(item['Id'])
    labels = item['Config']['Labels']
    require(labels.get('com.docker.compose.project') == 'modelmesh-tests'
            and labels.get('com.docker.compose.service') == service
            and item['Config']['Image'] == image)
    require(item['HostConfig']['PortBindings'] == {
        str(target) + '/tcp': [{'HostIp': '127.0.0.1', 'HostPort': port}]})
    data_mounts = [m for m in item['Mounts'] if m['Destination'] in ('/data', '/var/lib/postgresql/data')]
    require(len(data_mounts) == 1 and data_mounts[0].get('Name') == volume_name)
    if sys.argv[1] == 'ready':
        require(item['State']['Running'] and item['State'].get('Health', {}).get('Status') == 'healthy')
        print(service, 'container=' + item['Id'], 'image=' + item['Image'])
project_ids = set(run('docker', 'ps', '-a', '--no-trunc', '-q', '--filter',
                      'label=com.docker.compose.project=modelmesh-tests').split())
require(project_ids == known_ids)
PY
  }

  if [[ "$mode" == status ]]; then
    verify ready
    exit 0
  fi
  verify existing
  "${compose[@]}" up -d --no-build --pull missing --wait postgres redis
  verify ready
  psql=("${compose[@]}" exec -T postgres psql -X -v ON_ERROR_STOP=1 -U user -d modelmesh_test)
  state=/var/lib/postgresql/data/.modelmesh-test-schema.sha256
  current=$(sha256sum db/init.sql migrations/*.sql)
  previous=$("${compose[@]}" exec -T postgres sh -c 'if test -f "$1"; then cat "$1"; fi' sh "$state")
  exists=$("${compose[@]}" exec -T postgres psql -X -v ON_ERROR_STOP=1 -U user -d postgres -Atc \
    "SELECT 1 FROM pg_database WHERE datname='modelmesh_test'")
  apply_migration() {
    local migration="$1"
    if [[ "$migration" == migrations/003_add_supports_streaming.sql ]]; then
      local present
      present=$("${psql[@]}" -Atc "SELECT count(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='models' AND column_name='supports_streaming'")
      if [[ "$present" == 1 ]]; then
        echo 'Skipping historical 003: supports_streaming already exists; preserving seed customization'
        return
      fi
    fi
    "${psql[@]}" < "$migration"
  }
  if [[ "$exists" != 1 ]]; then
    [[ -z "$previous" ]] || { echo 'Test schema state exists without its database' >&2; exit 1; }
    "${compose[@]}" exec -T postgres psql -X -v ON_ERROR_STOP=1 -U user -d postgres \
      -c 'CREATE DATABASE modelmesh_test'
    "${psql[@]}" < db/init.sql
    for migration in migrations/*.sql; do
      apply_migration "$migration"
    done
  elif [[ "$current" != "$previous" ]]; then
    # Forward-only additions are deliberate; edited/removed/reordered SQL is refused.
    [[ -n "$previous" && "${MODEL_MESH_TEST_APPLY_MIGRATIONS:-}" == 1 ]] || {
      echo 'Unrecorded/changed test schema: inspect it; opt in to forward-only migrations explicitly' >&2
      exit 1
    }
    count=$(printf '%s\n' "$previous" | wc -l)
    [[ "$(printf '%s\n' "$current" | head -n "$count")" == "$previous" ]] || {
      echo 'Previously applied SQL changed; refusing automatic reapplication' >&2; exit 1;
    }
    while read -r digest migration; do
      [[ "$migration" == migrations/*.sql ]] || exit 1
      apply_migration "$migration"
    done < <(printf '%s\n' "$current" | tail -n +"$((count + 1))")
  fi
  # Verify required columns, named constraints, and both original seed rows.
  "${psql[@]}" <<'SQL'
DO $$ BEGIN
  IF (SELECT count(*) FROM information_schema.columns WHERE table_schema='public'
      AND table_name='models' AND column_name IN ('supports_streaming','canary_percent')) <> 2
    OR (SELECT count(*) FROM pg_constraint WHERE conrelid='models'::regclass
        AND conname IN ('models_protocol_chk','models_status_chk','models_canary_chk','models_name_version_key')) <> 4
    OR (SELECT count(*) FROM models WHERE name IN ('doc-ocr','asr') AND version='v1') <> 2
  THEN RAISE EXCEPTION 'test schema verification failed'; END IF;
END $$;
SQL
  printf '%s\n' "$current" | "${compose[@]}" exec -T postgres sh -c \
    'cat > "$1.tmp" && mv "$1.tmp" "$1"' sh "$state"
  echo 'Disposable test schema ready; existing inputs are not reapplied'
)
