#!/usr/bin/env python3
"""Decide whether an empty YouTube card fetch is a blip or an outage.

YouTube's RSS feed 404s/500s and times out for stretches. One failed daily run
harms nothing — the README is unchanged and tomorrow retries — so it stays
green. A feed that has been failing for RED_AFTER_HOURS (10) hours is a real
outage and should go red.

Only the feed is measured. Publishing cadence is deliberately not part of this:
a reachable feed clears the failure streak, so any number of quiet, upload-free
days can pass without a failure.

State lives in .github/youtube-feed-state.json as
{"failing_since": "<ISO UTC with +00:00>"} or {"failing_since": null}. Reads
FEED_OK ("true" when this run fetched cards), FEED_STATE_PATH (optional state
file override), and GITHUB_STEP_SUMMARY. Exits 1 only once the feed has been
failing for at least 10 hours.
"""
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

STATE = os.path.join(
    os.path.dirname(__file__), "..", ".github", "youtube-feed-state.json"
)
RED_AFTER_HOURS = 10


def _utc(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def load(path=STATE):
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if "failing_since" in data:
        raw = data["failing_since"]
        if raw is None:
            return None
        if not isinstance(raw, str):
            return None
        try:
            return _utc(datetime.fromisoformat(raw))
        except ValueError:
            return None
    if "consecutive_failures" in data:
        try:
            count = int(data["consecutive_failures"])
        except (TypeError, ValueError):
            return None
        if count >= 1:
            return datetime.now(timezone.utc)
        return None
    return None


def save(failing_since, path=STATE):
    value = _utc(failing_since).isoformat() if failing_since is not None else None
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(
        dir=directory, prefix=".youtube-feed-state-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"failing_since": value}, fh)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def next_failing_since(previous, feed_ok, now):
    if feed_ok:
        return None
    return _utc(previous if previous is not None else now)


def should_fail(failing_since, feed_ok, now):
    if feed_ok or failing_since is None:
        return False
    return _utc(now) - _utc(failing_since) >= timedelta(hours=RED_AFTER_HOURS)


def main(now=None):
    if now is None:
        now = datetime.now(timezone.utc)
    else:
        now = _utc(now)
    feed_ok = os.environ.get("FEED_OK") == "true"
    path = os.environ.get("FEED_STATE_PATH") or STATE
    previous = load(path)
    failing_since = next_failing_since(previous, feed_ok, now)
    if failing_since != previous:
        save(failing_since, path)
    if feed_ok:
        if previous is not None:
            print(
                "Cards produced — feed healthy; cleared a failure streak that "
                f"started {_utc(previous).isoformat()}."
            )
        else:
            print("Cards produced — feed healthy.")
        return 0
    elapsed = now - failing_since
    start = failing_since.isoformat()
    if should_fail(failing_since, feed_ok, now):
        days = max(1, math.ceil(elapsed.total_seconds() / 86400))
        day_word = "day" if days == 1 else "days"
        line = (
            f"No cards produced — feed has failed for {days} {day_word} "
            f"(since {start}), past the 10h threshold. This run's retries failed "
            "again; failing this run so the outage is visible."
        )
        print(f"::error::{line}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return 1
    print(
        f"::warning::No cards produced — feed has failed since {start}. "
        "This run's retries failed; next run tries again."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
