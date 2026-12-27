#!/usr/bin/env python3
"""Tests for the scripts that rewrite README.md.

Run with: python3 tests/test_cards.py  (exits non-zero on any failure)
"""
import io
import os
import sys
import tempfile
import types
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import fetch_cards
from feed_health import MAX_CONSECUTIVE_FAILURES, load, next_count, save, should_fail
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


def test_cards_match_the_readme_format():
    assert build_markdown(FEED).splitlines()[0] == CARD


def test_cards_stop_at_six():
    many = feed(*[(f"id{i}", f"video {i}", "2026-10-26T00:01:07+00:00") for i in range(8)])
    assert len(build_markdown(many).splitlines()) == 6


def test_fetch_main_writes_the_output_block():
    path = os.path.join(tempfile.mkdtemp(), "output")
    os.environ["GITHUB_OUTPUT"] = path
    os.environ["CHANNEL_ID"] = "test"
    try:
        fetch_main(lambda _channel_id: build_markdown(FEED))
    finally:
        os.environ.pop("GITHUB_OUTPUT", None)
        os.environ.pop("CHANNEL_ID", None)
    with open(path) as f:
        assert f.read() == "markdown<<CARDS_EOF\n" + build_markdown(FEED) + "\nCARDS_EOF\n"


def _fetch_with(urlopen, sleeps):
    original_urlopen = fetch_cards.urllib.request.urlopen
    original_time = fetch_cards.time
    fetch_cards.urllib.request.urlopen = urlopen
    fetch_cards.time = types.SimpleNamespace(sleep=sleeps.append)
    try:
        return fetch_cards.fetch("test")
    finally:
        fetch_cards.urllib.request.urlopen = original_urlopen
        fetch_cards.time = original_time


def _unavailable(request):
    raise urllib.error.HTTPError(
        request.full_url, 503, "Service Unavailable", {}, None
    )


def test_fetch_retries_through_a_transient_503():
    calls, sleeps = [], []

    def urlopen(request, timeout):
        calls.append(request)
        if len(calls) < 3:
            return _unavailable(request)
        return io.BytesIO(FEED.encode("utf-8"))

    assert _fetch_with(urlopen, sleeps) == build_markdown(FEED)
    assert len(calls) == 3
    assert sleeps == list(fetch_cards.RETRY_DELAYS[:2])


def test_fetch_gives_up_after_every_retry():
    calls, sleeps = [], []

    def urlopen(request, timeout):
        calls.append(request)
        return _unavailable(request)

    assert _fetch_with(urlopen, sleeps) == ""
    assert len(calls) == len(fetch_cards.RETRY_DELAYS) + 1
    assert sleeps == list(fetch_cards.RETRY_DELAYS)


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


def test_quiet_publishing_is_never_an_error():
    # Feed reachable is the only thing that matters; a long gap between
    # uploads must not fail, whatever the counts say.
    assert not should_fail(0, True)
    assert not should_fail(9, True)


def test_a_single_feed_failure_is_tolerated():
    assert next_count(0, False) == 1
    assert not should_fail(1, False)


def test_a_reachable_feed_resets_the_streak():
    assert next_count(2, True) == 0


def test_repeated_feed_failures_eventually_fail():
    count, outcomes = 0, []
    for _ in range(MAX_CONSECUTIVE_FAILURES):
        count = next_count(count, False)
        outcomes.append(should_fail(count, False))
    assert outcomes[:-1] == [False] * (MAX_CONSECUTIVE_FAILURES - 1)
    assert outcomes[-1] is True


def test_state_round_trips():
    path = os.path.join(tempfile.mkdtemp(), "state.json")
    save(2, path)
    assert load(path) == 2


def test_missing_state_reads_as_zero():
    assert load(os.path.join(tempfile.mkdtemp(), "absent.json")) == 0


def test_write_cards_main_leaves_readme_intact_on_error():
    # The write must happen only after inject() succeeds, or a bad run leaves
    # a zero-byte README behind.
    repo = tempfile.mkdtemp()
    target = os.path.join(repo, "README.md")
    with open(target, "w") as f:
        f.write(README)
    os.environ["MARKDOWN"] = ""
    os.environ["README_PATH"] = target
    try:
        write_cards_main()
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for empty markdown")
    finally:
        os.environ.pop("MARKDOWN", None)
        os.environ.pop("README_PATH", None)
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
    os.environ["MARKDOWN"] = CARDS
    os.environ["README_PATH"] = target
    cwd = os.getcwd()
    os.chdir(repo)
    try:
        write_cards_main()
    finally:
        os.chdir(cwd)
        os.environ.pop("MARKDOWN", None)
        os.environ.pop("README_PATH", None)
    with open(target) as f:
        out = f.read()
    assert CARDS.splitlines()[0] in out
    assert "old line" not in out


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"PASS {t.__name__}")
    print(f"\n{len(tests)} tests passed")
