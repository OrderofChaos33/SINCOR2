#!/usr/bin/env python3
"""
External Watchdog & Failover Monitor.

Polls a primary worker's healthcheck endpoint. If the primary misses
`FAILURE_THRESHOLD` consecutive checks, fires a backup/failover webhook.
Tracks state atomically on disk with hysteresis and a cooldown window
so duplicate failovers are not triggered during flapping or recovery.

Usage:
  # Continuous daemon mode (e.g. systemd service)
  python3 watchdog_failover.py

  # Single-check mode (e.g. cron job / timer)
  python3 watchdog_failover.py --once
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("watchdog_failover")


@dataclass(frozen=True)
class WatchdogConfig:
    primary_health_url: str
    failover_webhook_url: str
    recovery_webhook_url: Optional[str] = None
    poll_interval_seconds: int = 30
    health_timeout_seconds: int = 10
    failure_threshold: int = 3
    recovery_threshold: int = 2
    cooldown_seconds: int = 300
    state_file: Path = Path("./watchdog_state.json")
    auth_token: Optional[str] = None

    @classmethod
    def from_env(cls) -> "WatchdogConfig":
        primary = os.environ.get("PRIMARY_HEALTH_URL", "").strip()
        failover = os.environ.get("FAILOVER_WEBHOOK_URL", "").strip()
        if not primary or not failover:
            raise ValueError(
                "PRIMARY_HEALTH_URL and FAILOVER_WEBHOOK_URL must be set."
            )
        return cls(
            primary_health_url=primary,
            failover_webhook_url=failover,
            recovery_webhook_url=os.getenv("RECOVERY_WEBHOOK_URL") or None,
            poll_interval_seconds=int(os.getenv("POLL_INTERVAL_SECONDS", "30")),
            health_timeout_seconds=int(os.getenv("HEALTH_TIMEOUT_SECONDS", "10")),
            failure_threshold=int(os.getenv("FAILURE_THRESHOLD", "3")),
            recovery_threshold=int(os.getenv("RECOVERY_THRESHOLD", "2")),
            cooldown_seconds=int(os.getenv("COOLDOWN_SECONDS", "300")),
            state_file=Path(os.getenv("STATE_FILE", "./watchdog_state.json")),
            auth_token=os.getenv("WATCHDOG_AUTH_TOKEN") or None,
        )


@dataclass
class WatchdogState:
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    failover_active: bool = False
    last_failover_ts: float = 0.0
    last_recovery_ts: float = 0.0
    last_check_ts: float = 0.0
    last_error: str = ""

    @classmethod
    def load(cls, path: Path) -> "WatchdogState":
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(
                consecutive_failures=int(data.get("consecutive_failures", 0)),
                consecutive_successes=int(data.get("consecutive_successes", 0)),
                failover_active=bool(data.get("failover_active", False)),
                last_failover_ts=float(data.get("last_failover_ts", 0.0)),
                last_recovery_ts=float(data.get("last_recovery_ts", 0.0)),
                last_check_ts=float(data.get("last_check_ts", 0.0)),
                last_error=str(data.get("last_error", "")),
            )
        except Exception as exc:
            logger.warning("Failed to load state from %s (%s); starting fresh.", path, exc)
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        os.replace(tmp_path, path)


def _headers(auth_token: Optional[str]) -> dict[str, str]:
    headers = {"User-Agent": "external-watchdog/1.0"}
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    return headers


def check_primary_health(config: WatchdogConfig) -> tuple[bool, str]:
    req = urllib.request.Request(
        config.primary_health_url,
        method="GET",
        headers=_headers(config.auth_token),
    )
    try:
        with urllib.request.urlopen(req, timeout=config.health_timeout_seconds) as resp:
            if 200 <= resp.status < 300:
                return True, ""
            return False, f"unexpected HTTP status {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.reason}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def post_webhook(url: str, payload: dict, config: WatchdogConfig) -> bool:
    body = json.dumps(payload).encode("utf-8")
    headers = _headers(config.auth_token)
    headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=config.health_timeout_seconds) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        logger.error("Webhook POST to %s failed: %s", url, exc)
        return False


def run_check(config: WatchdogConfig) -> WatchdogState:
    now = time.time()
    state = WatchdogState.load(config.state_file)
    healthy, err = check_primary_health(config)
    state.last_check_ts = now

    if healthy:
        state.consecutive_failures = 0
        state.consecutive_successes += 1
        state.last_error = ""
        logger.info(
            "Primary healthy (consecutive_successes=%d, failover_active=%s)",
            state.consecutive_successes,
            state.failover_active,
        )

        if state.failover_active and state.consecutive_successes >= config.recovery_threshold:
            logger.info("Primary recovered; clearing failover state.")
            state.failover_active = False
            state.last_recovery_ts = now
            if config.recovery_webhook_url:
                post_webhook(
                    config.recovery_webhook_url,
                    {
                        "event": "primary_recovered",
                        "primary_url": config.primary_health_url,
                        "timestamp": now,
                        "consecutive_successes": state.consecutive_successes,
                    },
                    config,
                )
    else:
        state.consecutive_successes = 0
        state.consecutive_failures += 1
        state.last_error = err
        logger.warning(
            "Primary check failed (%d/%d): %s",
            state.consecutive_failures,
            config.failure_threshold,
            err,
        )

        in_cooldown = (now - state.last_failover_ts) < config.cooldown_seconds
        should_trigger = (
            state.consecutive_failures >= config.failure_threshold
            and not state.failover_active
            and not in_cooldown
        )
        if should_trigger:
            logger.error("Threshold reached; triggering failover webhook.")
            triggered = post_webhook(
                config.failover_webhook_url,
                {
                    "event": "failover_triggered",
                    "primary_url": config.primary_health_url,
                    "timestamp": now,
                    "consecutive_failures": state.consecutive_failures,
                    "error": err,
                },
                config,
            )
            if triggered:
                state.failover_active = True
                state.last_failover_ts = now
            else:
                logger.error("Failover webhook failed; will retry next cycle.")
        elif in_cooldown:
            logger.info("Failover suppressed by cooldown window (%ds).", config.cooldown_seconds)

    state.save(config.state_file)
    return state


def main() -> int:
    parser = argparse.ArgumentParser(description="External watchdog and failover monitor.")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single health check and exit (useful for cron/systemd timers).",
    )
    args = parser.parse_args()

    config = WatchdogConfig.from_env()
    if args.once:
        run_check(config)
        return 0

    running = True

    def _stop(signum, _frame):
        nonlocal running
        logger.info("Received signal %s; shutting down cleanly.", signum)
        running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    logger.info(
        "Watchdog started (target=%s, interval=%ds, fail_threshold=%d, cooldown=%ds)",
        config.primary_health_url,
        config.poll_interval_seconds,
        config.failure_threshold,
        config.cooldown_seconds,
    )
    while running:
        run_check(config)
        time.sleep(config.poll_interval_seconds)

    return 0


if __name__ == "__main__":
    sys.exit(main())
