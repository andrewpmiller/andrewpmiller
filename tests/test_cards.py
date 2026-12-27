#!/usr/bin/env python3
"""Tests for the scripts that rewrite README.md.

Run with: python3 tests/test_cards.py  (exits non-zero on any failure)
"""
import contextlib
import email.utils
import io
import json
import os
import ssl
import sys
import tempfile
import urllib.error
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import feed_health
import fetch_cards
from feed_health import (
    RED_AFTER_HOURS,
    load,
    main as health_main,
    next_failing_since,
    save,
    should_fail,
)
from fetch_cards import build_markdown, main as fetch_main
from write_cards import inject, main as write_cards_main

CARDS = (
    '[![A](https://ytcards.demolab.com/?id=1 "A")](https://youtu.be/1)\n'
    '[![B](https://ytcards.demolab.com/?id=2 "B")](https://youtu.be/2)'
)
README = (
    "# Hi\n"
    "<!-- BEGIN YOUTUBE-CARDS -->\n"
    "old line\n"
    "<!-- END YOUTUBE-CARDS -->\n"
    "bye\n"
)


def feed(*entries):
    return (
        '<?xml version="1.0" encoding="UTF-8"?><feed>'
        + "".join(
            f"<entry><yt:videoId>{video_id}</yt:videoId><title>{title}</title>"
            f"<published>{published}</published></entry>"
            for video_id, title, published in entries
        )
        + "</feed>"
    )


# The 10.25.2026 card below is copied from README.md, so its timestamp and
# encoding are the real ones: any change to the URL shape fails this test.
FEED = feed(
    ("62B-lts355c", "10.25.2026 - Acidic Euclidean Silliness.", "2026-10-26T00:01:07+00:00"),
    ("GQG2c6gQ0rk", "10.11.2026 - Definitely dub.", "2026-10-11T23:16:13+00:00"),
)
CARD = (
    '[![10.25.2026 - Acidic Euclidean Silliness.]'
    "(https://ytcards.demolab.com/?id=62B-lts355c"
    "&title=10.25.2026+-+Acidic+Euclidean+Silliness."
    "&lang=en&timestamp=1792972867&background_color=%230d1117&title_color=%23ffffff"
    "&stats_color=%23dedede&max_title_lines=1&width=250&border_radius=5 "
    '"10.25.2026 - Acidic Euclidean Silliness.")]'
    "(https://www.youtube.com/watch?v=62B-lts355c)"
)


def _run_captured(fn, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = fn(*args, **kwargs)
    return result, buf.getvalue()


@contextlib.contextmanager
def _env(**values):
    old = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def test_cards_match_the_readme_format():
    assert build_markdown(FEED).splitlines()[0] == CARD


def test_cards_stop_at_six():
    many = feed(*[(f"id{i}", f"video {i}", "2026-10-26T00:01:07+00:00") for i in range(8)])
    assert len(build_markdown(many).splitlines()) == 6


def test_fetch_main_writes_the_output_block():
    path = os.path.join(tempfile.mkdtemp(), "output")
    with _env(GITHUB_OUTPUT=path, CHANNEL_ID="test"):
        _run_captured(fetch_main, lambda _channel_id: build_markdown(FEED))
    with open(path) as f:
        assert f.read() == "markdown<<CARDS_EOF\n" + build_markdown(FEED) + "\nCARDS_EOF\n"


def _fetch_with(urlopen, clock=None):
    clock = clock or FakeClock()
    original_urlopen = fetch_cards.urllib.request.urlopen
    original_time = fetch_cards.time
    fetch_cards.urllib.request.urlopen = urlopen
    fetch_cards.time = clock
    try:
        result, log = _run_captured(fetch_cards.fetch, "test")
    finally:
        fetch_cards.urllib.request.urlopen = original_urlopen
        fetch_cards.time = original_time
    return result, log, clock


def _http_error(request, code, headers=None, body=b""):
    return urllib.error.HTTPError(
        request.full_url, code, f"HTTP {code}", headers, io.BytesIO(body)
    )


def test_fetch_retries_through_a_transient_503():
    calls = []

    def urlopen(request, timeout):
        calls.append(request)
        if len(calls) < 3:
            raise _http_error(request, 503, {})
        return io.BytesIO(FEED.encode("utf-8"))

    result, log, clock = _fetch_with(urlopen)
    assert result == build_markdown(FEED)
    assert len(calls) == 3
    assert clock.sleeps == [30, 60]
    assert "attempt 1/5" in log
    assert "503" in log
    assert "succeeded on attempt 3/5" in log
    assert log.count("User-Agent") == 1
    assert "channel_id=test" in log


def test_fetch_gives_up_after_every_retry():
    calls = []

    def urlopen(request, timeout):
        calls.append(request)
        raise _http_error(request, 503, {})

    result, log, clock = _fetch_with(urlopen)
    assert result == ""
    assert len(calls) == 5
    assert clock.sleeps == [30, 60, 120, 120]
    last = log.strip().splitlines()[-1]
    assert "5 attempt" in last
    assert "330s" in last


def test_fetch_non_retryable_statuses_return_at_once():
    for code in (404, 403):
        calls = []

        def urlopen(request, timeout, code=code):
            calls.append(request)
            raise _http_error(request, code, {})

        result, log, clock = _fetch_with(urlopen)
        assert result == ""
        assert len(calls) == 1
        assert clock.sleeps == []
        assert "not retrying" in log.lower()
        assert f"HTTP {code}" in log


def test_fetch_retries_url_error_and_timeout():
    for exc_factory in (
        lambda: urllib.error.URLError("temporary failure"),
        lambda: TimeoutError("timed out"),
    ):
        calls = []

        def urlopen(request, timeout, exc_factory=exc_factory):
            calls.append(request)
            if len(calls) == 1:
                raise exc_factory()
            return io.BytesIO(FEED.encode("utf-8"))

        result, log, clock = _fetch_with(urlopen)
        assert result == build_markdown(FEED)
        assert len(calls) == 2
        assert clock.sleeps == [30]


def test_fetch_ssl_cert_error_is_not_retried():
    calls = []

    def urlopen(request, timeout):
        calls.append(request)
        raise ssl.SSLCertVerificationError("bad certificate")

    result, log, clock = _fetch_with(urlopen)
    assert result == ""
    assert len(calls) == 1
    assert clock.sleeps == []
    assert "not retrying" in log.lower()


def test_fetch_retries_retryable_http_statuses():
    for code in (429, 500, 502, 504):
        calls = []

        def urlopen(request, timeout, code=code):
            calls.append(request)
            if len(calls) == 1:
                raise _http_error(request, code, {})
            return io.BytesIO(FEED.encode("utf-8"))

        result, log, clock = _fetch_with(urlopen)
        assert result == build_markdown(FEED)
        assert len(calls) == 2
        assert clock.sleeps == [30]


def test_fetch_retry_after_small_is_used_as_wait():
    calls = []

    def urlopen(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            raise _http_error(request, 429, {"Retry-After": "7"})
        return io.BytesIO(FEED.encode("utf-8"))

    result, log, clock = _fetch_with(urlopen)
    assert result == build_markdown(FEED)
    assert len(calls) == 2
    assert clock.sleeps == [7]
    assert "retry-after=7" in log


def test_fetch_retry_after_over_120_stops_after_that_attempt():
    calls = []

    def urlopen(request, timeout):
        calls.append(request)
        raise _http_error(request, 429, {"Retry-After": "121"})

    result, log, clock = _fetch_with(urlopen)
    assert result == ""
    assert len(calls) == 1
    assert clock.sleeps == []
    assert "121" in log
    assert "not retrying" in log.lower()


def test_fetch_retry_after_http_date_parsed():
    calls = []
    when = datetime.now(timezone.utc) + timedelta(seconds=200)
    raw = email.utils.format_datetime(when, usegmt=True)

    def urlopen(request, timeout):
        calls.append(request)
        raise _http_error(request, 503, {"Retry-After": raw})

    result, log, clock = _fetch_with(urlopen)
    assert result == ""
    assert len(calls) == 1
    assert clock.sleeps == []
    assert "not retrying" in log.lower()
    assert raw in log


def test_fetch_retry_after_missing_headers_does_not_crash():
    calls = []

    def urlopen(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            raise _http_error(request, 503, None)
        return io.BytesIO(FEED.encode("utf-8"))

    result, log, clock = _fetch_with(urlopen)
    assert result == build_markdown(FEED)
    assert len(calls) == 2
    assert clock.sleeps == [30]


def test_fetch_200_non_feed_body_is_retried():
    calls = []
    html = b"<html>\n<body>   not a feed\n</body></html>"

    def urlopen(request, timeout):
        calls.append(request)
        if len(calls) == 1:
            return io.BytesIO(html)
        return io.BytesIO(FEED.encode("utf-8"))

    result, log, clock = _fetch_with(urlopen)
    assert result == build_markdown(FEED)
    assert len(calls) == 2
    assert clock.sleeps == [30]
    assert "200 non-feed body" in log


def test_fetch_empty_feed_is_not_retried():
    calls = []

    def urlopen(request, timeout):
        calls.append(request)
        return io.BytesIO(feed().encode("utf-8"))

    result, log, clock = _fetch_with(urlopen)
    assert result == ""
    assert len(calls) == 1
    assert clock.sleeps == []
    assert "feed has no usable entries" in log


def test_fetch_stops_before_budget_is_exceeded():
    calls = []
    clock = FakeClock()

    def urlopen(request, timeout):
        calls.append(request)
        clock.now += 30
        raise _http_error(request, 503, {})

    result, log, clock = _fetch_with(urlopen, clock)
    assert result == ""
    assert len(calls) == 4
    assert clock.sleeps == [30, 60, 120]
    last = log.strip().splitlines()[-1]
    assert "4 attempt" in last


def test_inject_replaces_between_markers():
    out = inject(README, CARDS)
    assert "old line" not in out
    assert out.splitlines()[1] == "<!-- BEGIN YOUTUBE-CARDS -->"
    assert out.splitlines()[2] == CARDS.splitlines()[0]
    assert out.splitlines()[3] == CARDS.splitlines()[1]
    assert out.splitlines()[4] == "<!-- END YOUTUBE-CARDS -->"
    assert out.startswith("# Hi\n") and out.endswith("bye\n")


def test_inject_missing_markers_raises():
    try:
        inject("no markers here", CARDS)
    except ValueError:
        return
    raise AssertionError("expected ValueError when markers are missing")


def test_inject_empty_markdown_raises():
    try:
        inject(README, "   ")
    except ValueError:
        return
    raise AssertionError("expected ValueError when markdown is empty")


def _base_time():
    return datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


def test_health_first_failure_records_now_and_stays_green():
    path = os.path.join(tempfile.mkdtemp(), "state.json")
    start = _base_time()
    with _env(
        FEED_OK="false",
        FEED_STATE_PATH=path,
        GITHUB_STEP_SUMMARY=None,
        GITHUB_OUTPUT=os.path.join(tempfile.mkdtemp(), "out"),
    ):
        code, log = _run_captured(health_main, now=start)
        assert code == 0
        assert load(path) == start
        assert "::warning::" in log
        assert start.isoformat() in log

        code, log = _run_captured(health_main, now=start + timedelta(hours=9))
        assert code == 0
        assert load(path) == start
        assert "::warning::" in log
        assert start.isoformat() in log

        code, log = _run_captured(health_main, now=start + timedelta(hours=11))
        assert code == 1
        assert "::error::" in log
        assert start.isoformat() in log
        assert "1 day" in log


def test_health_day_count_pluralization():
    start = _base_time()
    for elapsed, expected in (
        (timedelta(hours=23, minutes=42), "1 day"),
        (timedelta(hours=47), "2 days"),
    ):
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        with _env(
            FEED_OK="false",
            FEED_STATE_PATH=path,
            GITHUB_STEP_SUMMARY=None,
        ):
            code, _ = _run_captured(health_main, now=start)
            assert code == 0
            code, log = _run_captured(health_main, now=start + elapsed)
            assert code == 1
            assert start.isoformat() in log
            assert expected in log


def test_health_success_clears_the_streak():
    path = os.path.join(tempfile.mkdtemp(), "state.json")
    start = _base_time()
    with _env(FEED_OK="false", FEED_STATE_PATH=path, GITHUB_STEP_SUMMARY=None):
        _run_captured(health_main, now=start)
        assert load(path) == start
    with _env(FEED_OK="true", FEED_STATE_PATH=path, GITHUB_STEP_SUMMARY=None):
        code, log = _run_captured(health_main, now=start + timedelta(hours=1))
        assert code == 0
        assert load(path) is None
        assert "Cards produced — feed healthy; cleared a failure streak" in log
        assert start.isoformat() in log

        code, log = _run_captured(health_main, now=start + timedelta(hours=2))
        assert code == 0
        assert "Cards produced — feed healthy." in log
        assert "cleared" not in log


def test_health_threshold_is_ten_hours():
    assert RED_AFTER_HOURS == 10
    start = _base_time()
    assert not should_fail(start, False, start + timedelta(hours=9, minutes=59))
    assert should_fail(start, False, start + timedelta(hours=10))
    assert not should_fail(start, True, start + timedelta(days=30))
    assert next_failing_since(None, False, start) == start
    assert next_failing_since(start, False, start + timedelta(hours=1)) == start
    assert next_failing_since(start, True, start + timedelta(hours=1)) is None


def test_health_save_only_when_value_changes():
    path = os.path.join(tempfile.mkdtemp(), "state.json")
    start = _base_time()
    original_save = feed_health.save
    saved = []

    def spy(value, p=feed_health.STATE):
        saved.append((value, p))
        return original_save(value, p)

    feed_health.save = spy
    try:
        with _env(FEED_OK="false", FEED_STATE_PATH=path, GITHUB_STEP_SUMMARY=None):
            _run_captured(health_main, now=start)
            assert len(saved) == 1
            assert saved[0][0] == start
            _run_captured(health_main, now=start + timedelta(hours=1))
            assert len(saved) == 1
        with _env(FEED_OK="true", FEED_STATE_PATH=path, GITHUB_STEP_SUMMARY=None):
            _run_captured(health_main, now=start + timedelta(hours=2))
            assert len(saved) == 2
            assert saved[1][0] is None
            _run_captured(health_main, now=start + timedelta(hours=3))
            assert len(saved) == 2
    finally:
        feed_health.save = original_save


def test_health_state_edge_cases():
    directory = tempfile.mkdtemp()
    assert load(os.path.join(directory, "absent.json")) is None

    corrupt = os.path.join(directory, "corrupt.json")
    with open(corrupt, "w") as f:
        f.write("{not json")
    assert load(corrupt) is None

    null_state = os.path.join(directory, "null.json")
    with open(null_state, "w") as f:
        json.dump({"failing_since": None}, f)
    assert load(null_state) is None

    zero = os.path.join(directory, "zero.json")
    with open(zero, "w") as f:
        json.dump({"consecutive_failures": 0}, f)
    assert load(zero) is None

    old = os.path.join(directory, "old.json")
    with open(old, "w") as f:
        json.dump({"consecutive_failures": 2}, f)
    before = datetime.now(timezone.utc)
    loaded = load(old)
    after = datetime.now(timezone.utc)
    assert loaded is not None
    assert loaded.tzinfo == timezone.utc
    assert before - timedelta(seconds=5) <= loaded <= after + timedelta(seconds=5)

    naive = os.path.join(directory, "naive.json")
    with open(naive, "w") as f:
        json.dump({"failing_since": "2026-01-01T00:00:00"}, f)
    assert load(naive) == datetime(2026, 1, 1, tzinfo=timezone.utc)

    round_trip = os.path.join(directory, "round.json")
    value = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    save(value, round_trip)
    with open(round_trip) as f:
        assert json.load(f) == {"failing_since": value.isoformat()}
    assert load(round_trip) == value
    save(None, round_trip)
    assert load(round_trip) is None
    assert all(not name.endswith(".tmp") for name in os.listdir(directory))


def test_health_main_env_paths_and_summary():
    directory = tempfile.mkdtemp()
    state_path = os.path.join(directory, "state.json")
    output_path = os.path.join(directory, "output")
    summary_path = os.path.join(directory, "summary.md")
    with open(output_path, "w") as f:
        f.write("")
    with open(summary_path, "w") as f:
        f.write("existing line\n")
    start = _base_time()
    original = {
        key: os.environ.get(key)
        for key in ("FEED_OK", "FEED_STATE_PATH", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")
    }
    with _env(
        FEED_OK="false",
        FEED_STATE_PATH=state_path,
        GITHUB_OUTPUT=output_path,
        GITHUB_STEP_SUMMARY=summary_path,
    ):
        code, log = _run_captured(health_main, now=start)
        assert code == 0
        with open(summary_path) as f:
            assert f.read() == "existing line\n"
        code, log = _run_captured(health_main, now=start + timedelta(hours=11))
        assert code == 1
        with open(summary_path) as f:
            summary = f.read()
        assert summary.startswith("existing line\n")
        assert "1 day" in summary
        assert start.isoformat() in summary
        assert "::error::" not in summary
        assert load(state_path) == start
    with _env(FEED_OK="true", FEED_STATE_PATH=state_path, GITHUB_OUTPUT=output_path):
        code, log = _run_captured(health_main, now=start + timedelta(hours=12))
        assert code == 0
        assert load(state_path) is None
    for key, value in original.items():
        assert os.environ.get(key) == value


def test_write_cards_main_leaves_readme_intact_on_error():
    # The write must happen only after inject() succeeds, or a bad run leaves
    # a zero-byte README behind.
    repo = tempfile.mkdtemp()
    target = os.path.join(repo, "README.md")
    with open(target, "w") as f:
        f.write(README)
    with _env(MARKDOWN="", README_PATH=target):
        try:
            _run_captured(write_cards_main)
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError for empty markdown")
    with open(target) as f:
        assert f.read() == README


def test_main_writes_the_section_to_readme_path():
    # The same script must serve an org profile (profile/README.md), not only
    # README.md at the repo root.
    repo = tempfile.mkdtemp()
    target = os.path.join(repo, "profile", "README.md")
    os.makedirs(os.path.dirname(target))
    with open(target, "w") as f:
        f.write(README)
    cwd = os.getcwd()
    os.chdir(repo)
    try:
        with _env(MARKDOWN=CARDS, README_PATH=target):
            _run_captured(write_cards_main)
    finally:
        os.chdir(cwd)
    with open(target) as f:
        out = f.read()
    assert CARDS.splitlines()[0] in out
    assert "old line" not in out


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            t()
        print(f"PASS {t.__name__}")
    print(f"\n{len(tests)} tests passed")
