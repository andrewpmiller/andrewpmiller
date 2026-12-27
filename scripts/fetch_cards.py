#!/usr/bin/env python3
"""Fetch the channel's newest videos from YouTube's RSS feed and emit card markdown.

Replaces the third-party github-readme-youtube-cards action: the same
ytcards.demolab.com URLs, no upstream action to break, and no re-split
workaround (that action collapsed the block onto one line).
"""
import email.utils
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import quote_plus

FEED_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
MAX_CARDS = 6
RETRY_DELAYS = (30, 60, 120, 120)
RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_FETCH_SECONDS = 420
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
REQUEST_TIMEOUT = 30


def _tag(entry: str, name: str) -> str:
    match = re.search(rf"<{name}>([^<]*)</{name}>", entry)
    return match.group(1) if match else ""


def build_markdown(feed: str, max_cards: int = MAX_CARDS) -> str:
    cards = []
    for entry in feed.split("<entry>")[1:]:
        video_id = _tag(entry, "yt:videoId")
        title = _tag(entry, "title")
        published = _tag(entry, "published")
        if not (video_id and title and published):
            continue
        timestamp = int(datetime.fromisoformat(published).timestamp())
        url = (
            f"https://ytcards.demolab.com/?id={video_id}&title={quote_plus(title)}"
            f"&lang=en&timestamp={timestamp}&background_color=%230d1117"
            f"&title_color=%23ffffff&stats_color=%23dedede&max_title_lines=1"
            f"&width=250&border_radius=5"
        )
        cards.append(
            f'[![{title}]({url} "{title}")](https://www.youtube.com/watch?v={video_id})'
        )
        if len(cards) == max_cards:
            break
    return "\n".join(cards)


def _decode(body) -> str:
    if body is None:
        return ""
    if isinstance(body, str):
        return body
    try:
        return body.decode("utf-8", "replace")
    except Exception:
        return ""


def _snippet(body) -> str:
    return re.sub(r"\s+", " ", _decode(body)).strip()[:120]


def _one_line(value) -> str:
    return re.sub(r"\s+", " ", str(value)).strip()


def _retry_after(exc):
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None, None
    try:
        raw = headers.get("Retry-After")
    except Exception:
        return None, None
    if raw is None:
        return None, None
    raw = str(raw)
    value = raw.strip()
    try:
        return int(value), raw
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None, raw
    if when is None:
        return None, raw
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    seconds = int((when - datetime.now(timezone.utc)).total_seconds())
    return max(0, seconds), raw


def _choose_wait(attempt, elapsed, retry_after, raw_after):
    if attempt >= MAX_ATTEMPTS:
        return None
    if retry_after is not None:
        if retry_after > 120:
            print(
                f"::error::not retrying: Retry-After {_one_line(raw_after)} exceeds 120s"
            )
            return None
        delay = retry_after
    else:
        delay = RETRY_DELAYS[attempt - 1]
    if elapsed + delay > MAX_FETCH_SECONDS:
        source = (
            f"Retry-After {_one_line(raw_after)}"
            if retry_after is not None
            else f"waiting {delay}s"
        )
        print(
            f"::error::not retrying: {source} would pass the "
            f"{MAX_FETCH_SECONDS}s budget"
        )
        return None
    return delay


def _finish(attempts, start, markdown="", warning=False):
    elapsed = time.monotonic() - start
    if markdown:
        print(f"fetch finished: {attempts} attempt(s), {elapsed:.0f}s elapsed")
    elif warning:
        print(
            f"::warning::YouTube feed fetch failed after {attempts} attempt(s), "
            f"{elapsed:.0f}s elapsed"
        )
    else:
        print(f"fetch finished: {attempts} attempt(s), {elapsed:.0f}s elapsed")
    return markdown


def fetch(channel_id: str) -> str:
    url = FEED_URL.format(channel_id=channel_id)
    user_agent = "Mozilla/5.0"
    print(f"GET {url} User-Agent: {user_agent}")
    start = time.monotonic()
    attempt = 0
    next_wait = None
    while attempt < MAX_ATTEMPTS:
        if next_wait is not None:
            elapsed = time.monotonic() - start
            if elapsed + next_wait > MAX_FETCH_SECONDS:
                print(
                    f"::error::not retrying: waiting {next_wait}s at t={elapsed:.0f}s "
                    f"would pass the {MAX_FETCH_SECONDS}s budget"
                )
                return _finish(attempt, start)
            time.sleep(next_wait)
            next_wait = None
        elapsed = time.monotonic() - start
        if elapsed + REQUEST_TIMEOUT > MAX_FETCH_SECONDS:
            print(
                f"::error::stopping before attempt {attempt + 1}/{MAX_ATTEMPTS} at "
                f"t={elapsed:.0f}s: a {REQUEST_TIMEOUT}s request would pass the "
                f"{MAX_FETCH_SECONDS}s budget"
            )
            return _finish(attempt, start)
        attempt += 1
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": user_agent},
            )
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            elapsed = time.monotonic() - start
            retry_after, raw_after = _retry_after(exc)
            try:
                error_body = exc.read()
            except Exception:
                error_body = b""
            print(
                f"attempt {attempt}/{MAX_ATTEMPTS} failed at t={elapsed:.0f}s: "
                f"HTTP {exc.code} {_one_line(exc.reason)}; "
                f"retry-after={_one_line(raw_after) if raw_after is not None else 'none'}; "
                f"body={_snippet(error_body)!r}"
            )
            if exc.code not in RETRY_STATUS:
                print(
                    f"::error::HTTP {exc.code} — not retrying: {_one_line(exc.reason)}"
                )
                return _finish(attempt, start)
            next_wait = _choose_wait(attempt, elapsed, retry_after, raw_after)
            if next_wait is None:
                return _finish(attempt, start, warning=attempt >= MAX_ATTEMPTS)
            continue
        except ssl.SSLCertVerificationError as exc:
            elapsed = time.monotonic() - start
            print(
                f"attempt {attempt}/{MAX_ATTEMPTS} failed at t={elapsed:.0f}s: "
                f"{_one_line(exc)}; retry-after=none; body=''"
            )
            print(
                f"::error::SSL certificate verification failed — not retrying: "
                f"{_one_line(exc)}"
            )
            return _finish(attempt, start)
        except (
            urllib.error.URLError,
            TimeoutError,
            ssl.SSLError,
            ConnectionError,
            OSError,
        ) as exc:
            elapsed = time.monotonic() - start
            retry_after, raw_after = _retry_after(exc)
            print(
                f"attempt {attempt}/{MAX_ATTEMPTS} failed at t={elapsed:.0f}s: "
                f"{_one_line(type(exc).__name__ + ': ' + str(exc))}; "
                f"retry-after={_one_line(raw_after) if raw_after is not None else 'none'}; "
                f"body={_snippet(getattr(exc, 'body', b''))!r}"
            )
            next_wait = _choose_wait(attempt, elapsed, retry_after, raw_after)
            if next_wait is None:
                return _finish(attempt, start, warning=attempt >= MAX_ATTEMPTS)
            continue

        elapsed = time.monotonic() - start
        text = _decode(body)
        if "<feed" not in text:
            print(
                f"attempt {attempt}/{MAX_ATTEMPTS} failed at t={elapsed:.0f}s: "
                f"200 non-feed body; retry-after=none; body={_snippet(body)!r}"
            )
            next_wait = _choose_wait(attempt, elapsed, None, None)
            if next_wait is None:
                return _finish(attempt, start, warning=attempt >= MAX_ATTEMPTS)
            continue
        markdown = build_markdown(text)
        if not markdown:
            print(
                f"attempt {attempt}/{MAX_ATTEMPTS} at t={elapsed:.0f}s: "
                f"feed has no usable entries; not retrying; body={_snippet(body)!r}"
            )
            return _finish(attempt, start)
        print(f"fetch succeeded on attempt {attempt}/{MAX_ATTEMPTS} at t={elapsed:.0f}s")
        return _finish(attempt, start, markdown)
    return _finish(attempt, start, warning=True)


def main(fetch_feed=fetch) -> None:
    markdown = fetch_feed(os.environ["CHANNEL_ID"])
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write("markdown<<CARDS_EOF\n")
        out.write(markdown + "\n")
        out.write("CARDS_EOF\n")
    print(f"Cards fetched: {len(markdown.splitlines())}")


if __name__ == "__main__":
    main()
