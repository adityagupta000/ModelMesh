import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any
from versioning import select_stable_and_canary, version_number as _version_number, AmbiguousVersions


@dataclass
class Stats:
    n: int
    err: float


@dataclass
class Config:
    min_requests: int = 30
    error_delta: float = 0.10


def decide(
    stable: Stats, canary: Stats, canary_percent: int, cfg: Config
) -> tuple[str, str]:
    if canary_percent == 0:
        return "noop", "canary already at 0"
    if canary_percent == 100:
        return "hold", "no comparable stable cohort"
    if not 0 < canary_percent < 100:
        return 'hold', 'invalid canary percentage'
    if stable.n < cfg.min_requests:
        return "hold", "not enough stable traffic"
    expected = stable.n * canary_percent / (100 - canary_percent)
    if expected >= cfg.min_requests and canary.n < 0.2 * expected:
        return (
            "rollback",
            f"canary starved: {canary.n} completed vs about {expected:.0f} expected",
        )
    if canary.n < cfg.min_requests:
        return "hold", "not enough canary traffic"
    if canary.err - stable.err > cfg.error_delta:
        return (
            "rollback",
            f"canary error rate {canary.err:.2f} vs stable {stable.err:.2f}",
        )
    return "hold", "healthy"


def query_model_stats(
    model_pairs: list[tuple[dict[str, Any], dict[str, Any]]],
    window_min: int,
    host: str,
    port: int,
) -> dict[str, tuple[Stats, Stats]]:
    import clickhouse_connect

    client = clickhouse_connect.get_client(host=host, port=port)
    results: dict[str, tuple[Stats, Stats]] = {}
    query = """
        SELECT model_version, count() AS n,
               countIf(status = 'error') / count() AS err
        FROM request_metrics
        WHERE model_name = {name:String}
          AND timestamp > now() - INTERVAL {window:UInt32} MINUTE
        GROUP BY model_version
    """

    try:
        for stable, canary in model_pairs:
            rows = client.query(
                query,
                parameters={"name": canary["name"], "window": window_min},
            ).result_rows
            stats = {version: Stats(int(n), float(err)) for version, n, err in rows}
            results[canary["name"]] = (
                stats.get(stable["version"], Stats(0, 0.0)),
                stats.get(canary["version"], Stats(0, 0.0)),
            )
    finally:
        client.close()
    return results


def rollout_timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
            raise ValueError
        if parsed > datetime.now(timezone.utc):
            raise ValueError
        return parsed
    except ValueError:
        raise argparse.ArgumentTypeError('must be a past UTC timestamp with an explicit offset') from None


def apply_eligibility(stable, canary, percent, cfg, started_at, window_min, confirmed, now):
    """Completion imbalance alone never authorizes a write."""
    if not started_at:
        return False, 'rollout start required'
    if (now - started_at).total_seconds() < window_min * 60:
        return False, 'full rollout window has not elapsed'
    if not confirmed:
        return False, 'comparable unpinned traffic and healthy metrics window must be confirmed'
    if not 0 < percent < 100:
        return False, 'no comparable stable cohort'
    if (stable.n < cfg.min_requests or canary.n < cfg.min_requests
            or canary.err - stable.err <= cfg.error_delta):
        return False, 'adequately sampled error delta required; starvation is advisory only'
    return True, 'adequately sampled error-rate rollback'


def _positive_int(value: str) -> int:
    try:
        result = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if result < 1:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return result


def _error_delta(value: str) -> float:
    try:
        result = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not 0 <= result <= 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate active model canaries.")
    parser.add_argument("--window-min", type=_positive_int, default=10)
    parser.add_argument("--min-requests", type=_positive_int, default=30)
    parser.add_argument("--error-delta", type=_error_delta, default=0.10)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument('--rollout-started-at', type=rollout_timestamp)
    parser.add_argument('--confirm-comparable-window', action='store_true')
    args = parser.parse_args(argv)

    gateway_url = os.getenv("GATEWAY_URL", "http://localhost:8000").rstrip("/")
    admin_key = os.getenv("ADMIN_KEY")
    if args.apply and not admin_key:
        parser.error("--apply requires ADMIN_KEY in the environment")

    clickhouse_port = _positive_int(os.getenv("CLICKHOUSE_PORT", "8123"))

    import httpx

    with httpx.Client(timeout=10.0) as http:
        response = http.get(f"{gateway_url}/v1/models")
        response.raise_for_status()
        models = response.json()
        if not isinstance(models, list):
            raise ValueError("GET /v1/models did not return a JSON array")

        grouped: dict[str, list[dict[str, Any]]] = {}
        for model in models:
            grouped.setdefault(model["name"], []).append(model)

        model_pairs = []
        for name in sorted(grouped):
            try:
                pair = select_stable_and_canary(grouped[name])
            except AmbiguousVersions:
                print(json.dumps({'model': name, 'decision': 'hold', 'applied': False,
                                  'reason': 'ambiguous or malformed versions require operator remediation'}))
                continue
            if pair:
                model_pairs.append(pair)
        query_pairs = [
            pair for pair in model_pairs if pair[1]["canary_percent"] > 0
        ]
        metrics_available = True
        try:
            stats_by_model = query_model_stats(
                query_pairs,
                args.window_min,
                os.getenv("CLICKHOUSE_HOST", "clickhouse"),
                clickhouse_port,
            ) if query_pairs else {}
        except Exception:
            metrics_available = False
            stats_by_model = {}

        output = []
        for stable_model, canary_model in model_pairs:
            if canary_model["canary_percent"] == 0:
                stable_stats, canary_stats = Stats(0, 0.0), Stats(0, 0.0)
            else:
                stable_stats, canary_stats = stats_by_model.get(canary_model["name"], (Stats(0, 0.0), Stats(0, 0.0)))
            decision, reason = decide(
                stable_stats,
                canary_stats,
                canary_model["canary_percent"],
                Config(args.min_requests, args.error_delta),
            )
            applied = False
            eligible, apply_reason = apply_eligibility(
                stable_stats, canary_stats, canary_model['canary_percent'],
                Config(args.min_requests, args.error_delta), args.rollout_started_at,
                args.window_min, args.confirm_comparable_window, datetime.now(timezone.utc))
            if not metrics_available:
                eligible, apply_reason = False, 'metrics unavailable; no write'
            if args.apply and decision == "rollback" and eligible:
                fresh = http.get(f'{gateway_url}/v1/models')
                fresh.raise_for_status()
                try:
                    pair = select_stable_and_canary([m for m in fresh.json() if m['name'] == canary_model['name']])
                except AmbiguousVersions:
                    pair = None
                fields = ('id', 'version', 'status', 'canary_percent')
                unchanged = pair is not None and all(
                    all(old[field] == new[field] for field in fields)
                    for old, new in zip((stable_model, canary_model), pair))
                if not unchanged:
                    eligible, apply_reason = False, 'model pair changed; no write'
            if args.apply and decision == 'rollback' and eligible:
                patch = http.patch(
                    f"{gateway_url}/v1/models/{canary_model['id']}",
                    json={"canary_percent": 0},
                    headers={"Authorization": f"Bearer {admin_key}"},
                )
                patch.raise_for_status()
                applied = True

            output.append(
                {
                    "ts": datetime.now(timezone.utc).isoformat().replace(
                        "+00:00", "Z"
                    ),
                    "model": canary_model["name"],
                    "stable": stable_model["version"],
                    "canary": canary_model["version"],
                    "canary_percent": canary_model["canary_percent"],
                    "stable_stats": asdict(stable_stats),
                    "canary_stats": asdict(canary_stats),
                    "decision": decision,
                    "reason": reason,
                    "applied": applied,
                    'eligible': eligible,
                    'apply_state': 'eligible' if eligible else 'hold',
                    'apply_reason': apply_reason,
                    'evidence_limits': 'Completions include pins, omit unfinished work and may lose metrics; final read/PATCH race remains.',
                }
            )

    for record in output:
        print(json.dumps(record))
    return 0


if __name__ == "__main__":
    sys.exit(main())
