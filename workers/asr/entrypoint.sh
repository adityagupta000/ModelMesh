#!/bin/bash
set -e
cd /app
pids=()

stop_children() {
    trap - TERM INT
    if (( ${#pids[@]} )); then
        kill "${pids[@]}" 2>/dev/null || true
        wait "${pids[@]}" 2>/dev/null || true
    fi
}
trap 'stop_children; exit 0' TERM INT

uvicorn main:app --host 0.0.0.0 --port 8002 &
pids+=($!)
python grpc_server.py &
pids+=($!)
python consumer.py &
pids+=($!)

wait -n "${pids[@]}" || true
stop_children
exit 1
