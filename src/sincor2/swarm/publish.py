"""Marketplace bridge: compose (and optionally post) task listings.

A task may be published iff every dependency is closed, it is not closed
itself, and it has no published event yet. seed_key is the task_key, so the
platform dedupes and re-running publish converges instead of flooding the
board.

Dry-run is the default: payloads are composed and returned, and NOTHING is
recorded. Live mode posts through an injectable Publisher client and records a
published event only on success.
"""

from __future__ import annotations

import json
import os
import urllib.request

PROOF_REQUIREMENT = "PR + test command + output"
DEFAULT_BASE_URL = "https://getsincor.com"
TASKS_PATH = "/v1/a2a/tasks"


class PublishError(Exception):
    """The publisher rejected or failed a listing."""


def eligible_keys(catalog, states):
    """Task keys that may be published right now (see module docstring)."""
    keys = []
    for key in catalog.keys():
        state = states[key]
        if state.status == "closed" or state.published:
            continue
        task = catalog.get(key)
        deps = task.get("depends_on") or []
        if all(states[dep].status == "closed" for dep in deps):
            keys.append(key)
    # Deterministic composition order: product, then task_key. (Depth
    # ordering matters for next_task's critical path, not for listings.)
    keys.sort(key=lambda k: (catalog.get(k)["project_id"], k))
    return keys


def compose_payload(task):
    return {
        "seed_key": task["task_key"],
        "title": task["title"],
        "description": task["description"],
        "bounty_axm": task.get("bounty_axm", 0),
        "project_id": task["project_id"],
        "task_key": task["task_key"],
        "proof_requirement": PROOF_REQUIREMENT,
    }


class HttpPublisher:
    """Default publisher: POSTs the payload as JSON to the marketplace.

    Records nothing itself; the caller records the published event only when
    publish() returns a market task id.
    """

    def __init__(self, base_url=None, timeout=30):
        self.base_url = (
            base_url or os.environ.get("SINCOR_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.timeout = timeout

    def publish(self, payload):
        url = self.base_url + TASKS_PATH
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = response.status
                raw = response.read().decode("utf-8")
        except Exception as exc:  # HTTPError, URLError, timeouts
            raise PublishError(f"POST {url} failed: {exc}") from exc
        if not (200 <= status < 300):
            raise PublishError(f"POST {url} returned HTTP {status}")
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise PublishError(f"POST {url} returned non-JSON body") from exc
        market_task_id = data.get("task_id") or data.get("id")
        if not market_task_id:
            raise PublishError(f"POST {url} response carried no task id")
        return market_task_id


def publish(runner, limit=None, live=False, publisher=None, now=None):
    """Compose payloads for eligible tasks; post them when live.

    Returns a list of dicts: the payload, plus "market_task_id" when a live
    publish succeeded. Dry-run records no events.
    """
    catalog = runner.catalog
    states = runner.states(now=now)
    keys = eligible_keys(catalog, states)
    if limit is not None:
        keys = keys[:limit]
    results = []
    for key in keys:
        payload = compose_payload(catalog.get(key))
        if live:
            client = publisher if publisher is not None else HttpPublisher()
            market_task_id = client.publish(payload)
            runner.record_published(key, market_task_id, now=now)
            payload = dict(payload, market_task_id=market_task_id)
        results.append(payload)
    return results
