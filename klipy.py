#!/usr/bin/env python3
"""Fetch a random GIF from Klipy that matches the configured tags.

Klipy's v2 API is a drop-in replacement for the Tenor API that Google shut down
in June 2026, so the request/response shape here is the familiar Tenor one.

Tags come in two groups:

* required tags must *all* match (AND),
* optional tags must have *at least one* match (OR).

So with required=("anime") and optional=("happy" "sad"), a GIF has to be
tagged anime and be either happy or sad. Queries combine the groups (e.g.
"anime happy"), so the API returns results near the intersection instead of
three disjoint result sets. Results are checked against their Klipy
tags/title/description, so unrelated GIFs that the search happened to return
are dropped. The chosen GIF is downloaded, resized to the requested width and
stored in a small LRU cache. Search results are reused until they have all
been shown, then refreshed with the API's pagination cursor, bounded by an
hourly call budget. The path of the resized file is printed on stdout;
everything else goes to stderr.

Only the Python standard library is required. Resizing uses Pillow (via
resize.py) when it is installed, and falls back to ImageMagick otherwise.
"""

import argparse
import gzip
import hashlib
import json
import math
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import fcntl
except ImportError:  # non-Unix; prefetch locking is best-effort
    fcntl = None

DEFAULT_API_BASE = "https://api.klipy.com/v2"
USER_AGENT = "anime-colorscript/1.0"

# Smallest first. A format is only used if it is wide enough for the target,
# otherwise the smallest affordable format wins.
FORMAT_ORDER = ("tinygif", "mediumgif", "gif")
MIN_WIDTH_RATIO = 0.4

MAX_ATTEMPTS = 6
HISTORY_SIZE = 200
POOL_VERSION = 3
POOL_FILES_TO_KEEP = 20
DEFAULT_HOURLY_BUDGET = 100
DEFAULT_MIN_REFRESH_INTERVAL = 30

DEBUG = False


class KlipyError(RuntimeError):
    def __init__(self, message, quota=False):
        super().__init__(message)
        # True when the API refused the call because the plan quota or rate
        # limit was hit, so retrying right away would just waste calls.
        self.quota = quota


def is_quota_message(message):
    lowered = message.casefold()
    return any(
        needle in lowered
        for needle in (
            "quota",
            "rate limit",
            "rate-limit",
            "too many requests",
            "limit exceeded",
            "exceeded your",
        )
    )


def debug(message):
    if DEBUG:
        print(f"[klipy] {message}", file=sys.stderr)


def warn(message):
    print(f"[klipy] {message}", file=sys.stderr)


def normalize_words(text):
    # Unicode-aware: keep letters and digits, split on everything else.
    return re.findall(r"[^\W_]+", text.casefold(), flags=re.UNICODE)


def tag_matches(tag, words, normalized_text):
    """Return True when `tag` appears in the result metadata."""
    tag_words = normalize_words(tag)
    if not tag_words:
        return False
    if len(tag_words) == 1:
        word = tag_words[0]
        candidates = {word}
        if word.endswith("s"):
            candidates.add(word[:-1])
        else:
            candidates.add(word + "s")
        if candidates & words:
            return True
        # Scripts without spaces (CJK, etc.) stay one token, so fall back to
        # a substring check for non-ASCII tags.
        return not word.isascii() and word in normalized_text
    # Multi-word tags are matched as a phrase.
    phrase = " ".join(tag_words)
    return f" {phrase} " in f" {normalized_text} "


def matched_tags(result, tags):
    metadata = list(result.get("tags") or [])
    metadata.append(result.get("title") or "")
    metadata.append(result.get("content_description") or "")
    normalized_text = " ".join(normalize_words(" ".join(metadata)))
    words = set(normalized_text.split())
    return [tag for tag in tags if tag_matches(tag, words, normalized_text)]


def split_matches(result, required, optional):
    """Return (matched, missing_required, matched_optional) for a result."""
    matched = set(matched_tags(result, list(required) + list(optional)))
    missing = [tag for tag in required if tag not in matched]
    optional_hit = [tag for tag in optional if tag in matched]
    return matched, missing, optional_hit


def result_matches(result, required, optional):
    """True when every required tag and at least one optional tag match."""
    _matched, missing, optional_hit = split_matches(result, required, optional)
    if missing:
        return False
    return bool(optional_hit) or not optional


def api_error_message(raw):
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    messages = (payload.get("errors") or {}).get("message")
    if isinstance(messages, list):
        return "; ".join(str(item) for item in messages)
    if isinstance(messages, str):
        return messages
    return raw


def api_search(query, args, pos=None, randomize=True):
    params = {
        "key": args.api_key,
        "q": query,
        "limit": str(args.limit),
        "media_filter": "gif,mediumgif,tinygif",
        "contentfilter": args.content_filter,
        "locale": args.locale,
        "country": args.country,
        # "random": True,
    }
    if pos:
        # Continue from the cursor the API returned last time. Random ordering
        # would make the cursor meaningless, so it is only used for page 1.
        params["pos"] = pos
    elif randomize:
        params["random"] = "true"
    url = f"{args.api_base.rstrip('/')}/search?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "gzip",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:
            raw = response.read()
            if response.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            payload = json.loads(raw)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400].strip()
        message = api_error_message(detail)
        raise KlipyError(
            f"Klipy API returned HTTP {exc.code} for {query!r}: {message}",
            quota=exc.code == 429 or is_quota_message(message),
        ) from exc
    except urllib.error.URLError as exc:
        raise KlipyError(f"cannot reach the Klipy API: {exc.reason}") from exc
    except TimeoutError as exc:
        raise KlipyError(f"Klipy API timed out for {query!r}") from exc
    except json.JSONDecodeError as exc:
        raise KlipyError(f"Klipy API sent invalid JSON for {query!r}") from exc

    return payload.get("results") or [], payload.get("next") or ""


def rotation_path(cache_dir, optional):
    digest = hashlib.sha256(
        "|".join(tag.casefold() for tag in optional).encode("utf-8")
    ).hexdigest()[:16]
    return os.path.join(cache_dir, "tag-rotation", f"{digest}.json")


def rotation_step(size, tag_limit):
    """Largest step <= tag_limit that is coprime with the tag count.

    A step that shares a factor with the list size only visits part of the
    list (e.g. step 2 over 4 tags gives just two of the possible batches).
    """
    for step in range(min(tag_limit, size), 0, -1):
        if math.gcd(step, size) == 1:
            return step
    return 1


def next_optional_batch(cache_dir, optional, tag_limit):
    """Rotate through the optional tags instead of sampling randomly.

    A random sample can pick the same tag on every refresh, and a large
    per-query limit means that tag then dominates the pool for dozens of runs.
    A persisted cursor guarantees every tag gets a turn.
    """
    if not optional:
        return []
    if not tag_limit or len(optional) <= tag_limit:
        debug(f"optional tags: using all {len(optional)} ({', '.join(optional)})")
        return list(optional)

    size = len(optional)
    step = rotation_step(size, tag_limit)
    path = rotation_path(cache_dir, optional)
    start = None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        start = int(data.get("next", 0))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        start = random.randrange(size)
    start %= size

    batch = [optional[(start + i) % size] for i in range(tag_limit)]

    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"next": (start + step) % size}, handle)
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
        rotation_files = [
            os.path.join(directory, name)
            for name in os.listdir(directory)
            if name.endswith(".json")
        ]
        rotation_files.sort(key=os.path.getmtime, reverse=True)
        for old in rotation_files[POOL_FILES_TO_KEEP:]:
            os.unlink(old)
    except OSError:
        pass

    debug(
        f"optional tags: {len(optional)} configured, rotating to "
        f"{len(batch)} ({', '.join(batch)})"
    )
    return batch


def planned_queries(required, optional, tag_limit):
    optional_count = len(optional) if not tag_limit else min(tag_limit, len(optional))
    return (1 if required else 0) + optional_count


def build_queries(required, optional, tag_limit, cache_dir):
    """Build search queries that target the required/optional intersection.

    Searching every tag on its own returns disjoint sets: the "anime" query
    has anime GIFs without "girl", the "girl" query has girl GIFs without
    "anime", so almost nothing survives an AND filter. Combining the required
    tags and adding one optional tag keeps the results dense.
    """
    batch = next_optional_batch(cache_dir, optional, tag_limit)
    if not required:
        return batch

    base = " ".join(required)
    return [base] + [f"{base} {tag}" for tag in batch]


def gather_results(queries, args, cursors=None):
    """Search every query in parallel.

    Returns (results, next_cursors). A query whose page had no `next` is left
    out of next_cursors, so the following refresh starts from page 1 again.
    """
    results = {}
    errors = []
    quota = False
    cursors = cursors or {}
    # Keep cursors for queries that weren't part of this refresh, so a tag
    # that gets sampled again later resumes where it left off.
    next_cursors = dict(cursors)

    with ThreadPoolExecutor(max_workers=min(8, len(queries))) as pool:
        futures = {
            pool.submit(api_search, query, args, cursors.get(query)): query
            for query in queries
        }
        for future in as_completed(futures):
            query = futures[future]
            try:
                found, cursor = future.result()
            except KlipyError as exc:
                errors.append(str(exc))
                quota = quota or exc.quota
                debug(str(exc))
                if query in cursors:
                    # Keep the cursor so the next refresh retries this page.
                    next_cursors[query] = cursors[query]
                continue

            debug(f"{query!r}: {len(found)} result(s)")
            if cursor:
                next_cursors[query] = cursor
            else:
                # This query has no more pages; start it from page 1 next time.
                next_cursors.pop(query, None)
            for item in found:
                result_id = item.get("id")
                if not result_id:
                    continue
                if result_id in results:
                    results[result_id]["_search_queries"].append(query)
                else:
                    item["_search_queries"] = [query]
                    results[result_id] = item

    if quota:
        # One of the queries was refused for quota reasons. Even if the others
        # returned results, stop spending calls after this run.
        args.quota_hit = True

    if not results:
        if errors:
            raise KlipyError(errors[0], quota=quota)
        raise KlipyError("Klipy returned no results for the configured tags")

    return list(results.values()), next_cursors


def media_width(media):
    dims = media.get("dims") or []
    try:
        return int(dims[0])
    except (IndexError, TypeError, ValueError):
        return 0


def media_size(media):
    try:
        return int(media.get("size"))
    except (TypeError, ValueError):
        return sys.maxsize


def pick_media(result, target_width, max_bytes, forced_format):
    formats = result.get("media_formats") or {}
    if forced_format != "auto":
        media = formats.get(forced_format)
        if not media:
            return None
        return forced_format, media

    options = [(name, formats[name]) for name in FORMAT_ORDER if name in formats]
    if not options:
        options = list(formats.items())
    if not options:
        return None

    affordable = [option for option in options if media_size(option[1]) <= max_bytes]
    pool = affordable or options

    wide_enough = [
        option
        for option in pool
        if media_width(option[1]) >= target_width * MIN_WIDTH_RATIO
    ]
    if wide_enough:
        pool = wide_enough

    pool.sort(key=lambda option: media_size(option[1]))
    return pool[0]


def download(url, destination, args):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    written = 0

    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:
            content_type = (response.headers.get("Content-Type") or "").lower()
            if content_type and not content_type.startswith(
                ("image/", "application/octet-stream")
            ):
                raise KlipyError(f"unexpected content type {content_type!r}")

            with open(destination, "wb") as handle:
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > args.max_bytes:
                        raise KlipyError(
                            f"GIF is larger than the {args.max_bytes} byte limit"
                        )
                    handle.write(chunk)
    except urllib.error.HTTPError as exc:
        raise KlipyError(f"download failed with HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise KlipyError(f"download failed: {exc.reason}") from exc
    except TimeoutError as exc:
        raise KlipyError("download timed out") from exc

    if written == 0:
        raise KlipyError("download was empty")

    with open(destination, "rb") as handle:
        magic = handle.read(6)
    if magic not in (b"GIF87a", b"GIF89a"):
        raise KlipyError("downloaded file is not a GIF")


def resize_gif_file(source, destination, width):
    """Resize using ImageMagick when available, else Pillow (via resize.py)."""
    errors = []

    magick = shutil.which("magick") or shutil.which("convert")
    if magick:
        command = [
            magick,
            source,
            "-coalesce",
            "-resize",
            f"{width}x",
            "-strip",
            "-layers",
            "Optimize",
            destination,
        ]
        try:
            subprocess.run(
                command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
            return
        except subprocess.CalledProcessError as exc:
            message = exc.stderr.decode("utf-8", "replace").strip()
            errors.append(f"ImageMagick: {message}")
            debug(f"ImageMagick failed to resize the GIF ({message}); trying Pillow")
    else:
        debug("ImageMagick is not available; trying Pillow")

    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import resize as resize_module

        resize_module.resize_file(source, destination, width)
        return
    except Exception as exc:
        errors.append(f"Pillow: {exc}")
        debug(f"Pillow failed to resize the GIF ({exc})")

    raise KlipyError("could not resize the GIF: " + "; ".join(errors))


def safe_id(result_id):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(result_id)) or "gif"


def history_path(cache_dir):
    return os.path.join(cache_dir, "history.txt")


def load_history(cache_dir):
    try:
        with open(history_path(cache_dir), "r", encoding="utf-8") as handle:
            return [line.strip() for line in handle if line.strip()]
    except FileNotFoundError:
        return []


def save_history(cache_dir, history):
    path = history_path(cache_dir)
    fd, temporary = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(history[:HISTORY_SIZE]) + "\n")
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def remove_stale_temps(directory, max_age=3600):
    """Delete temp files abandoned by an interrupted download or resize."""
    cutoff = time.time() - max_age
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        temporary = (
            name.endswith(".part")
            or name.endswith(".tmp")
            or (name.startswith("tmp") and name.endswith(".gif"))
        )
        if not temporary:
            continue
        path = os.path.join(directory, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.unlink(path)
                debug(f"removed stale temp file {name}")
        except OSError:
            pass


def prune_cache(cache_dir, keep):
    remove_stale_temps(cache_dir)
    compact_call_log(cache_dir)
    if keep <= 0:
        return
    files = [
        os.path.join(cache_dir, name)
        for name in os.listdir(cache_dir)
        if name.endswith(".gif")
    ]
    files.sort(key=lambda path: os.path.getmtime(path), reverse=True)
    for path in files[keep:]:
        try:
            os.unlink(path)
            debug(f"pruned {os.path.basename(path)}")
        except OSError:
            pass


def acquire_prefetch_lock(cache_dir):
    """Return a lock handle, False if another prefetch holds it, or None."""
    if fcntl is None:
        return None
    try:
        handle = open(os.path.join(cache_dir, "prefetch.lock"), "w")
    except OSError:
        return None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    return handle


def pool_key(args, tags):
    payload = {
        "v": POOL_VERSION,
        "base": args.api_base.rstrip("/"),
        "tags": sorted(tag.casefold() for tag in tags),
        "limit": args.limit,
        "content_filter": args.content_filter,
        "locale": args.locale,
        "country": args.country,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return digest[:16]


def pool_dir(cache_dir):
    return os.path.join(cache_dir, "pools")


def load_pool(cache_dir, key, ttl):
    """Return (results, cursors) from a fresh pool, or (None, {})."""
    if ttl <= 0:
        return None, {}
    path = os.path.join(pool_dir(cache_dir), f"{key}.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None, {}
    try:
        created = float(data.get("created", 0))
    except (TypeError, ValueError):
        return None, {}
    if time.time() - created > ttl:
        debug("cached search results are stale")
        return None, {}
    results = data.get("results")
    if not isinstance(results, list) or not results:
        return None, {}
    cursors = data.get("cursors")
    if not isinstance(cursors, dict):
        cursors = {}
    debug(f"reusing {len(results)} cached search result(s), no API call")
    return results, cursors


def pool_age_seconds(cache_dir, key):
    path = os.path.join(pool_dir(cache_dir), f"{key}.json")
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return None


def save_pool(cache_dir, key, results, cursors=None):
    directory = pool_dir(cache_dir)
    os.makedirs(directory, exist_ok=True)
    remove_stale_temps(directory)
    fd, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "created": time.time(),
                    "results": results,
                    "cursors": cursors or {},
                },
                handle,
            )
        os.replace(temporary, os.path.join(directory, f"{key}.json"))
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass

    files = [
        os.path.join(directory, name)
        for name in os.listdir(directory)
        if name.endswith(".json")
    ]
    files.sort(key=lambda path: os.path.getmtime(path), reverse=True)
    for path in files[POOL_FILES_TO_KEEP:]:
        try:
            os.unlink(path)
        except OSError:
            pass


def cooldown_remaining(cache_dir):
    path = os.path.join(cache_dir, "cooldown")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            expiry = float(handle.read().strip())
    except (OSError, ValueError):
        return 0.0
    remaining = expiry - time.time()
    if remaining <= 0:
        try:
            os.unlink(path)
        except OSError:
            pass
        return 0.0
    return remaining


def set_cooldown(cache_dir, seconds):
    if seconds <= 0:
        return
    try:
        with open(os.path.join(cache_dir, "cooldown"), "w", encoding="utf-8") as handle:
            handle.write(f"{time.time() + seconds:.0f}\n")
    except OSError:
        pass


def calls_in_last_hour(cache_dir):
    now = time.time()
    path = os.path.join(cache_dir, "api-calls.log")
    stamps = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    stamp = float(line.strip())
                except ValueError:
                    continue
                if now - stamp < 3600:
                    stamps.append(stamp)
    except OSError:
        return []
    return stamps


def record_api_calls(cache_dir, count):
    if count <= 0:
        return
    now = time.time()
    try:
        with open(
            os.path.join(cache_dir, "api-calls.log"), "a", encoding="utf-8"
        ) as handle:
            for _ in range(count):
                handle.write(f"{now:.3f}\n")
    except OSError:
        pass


def compact_call_log(cache_dir):
    stamps = calls_in_last_hour(cache_dir)
    path = os.path.join(cache_dir, "api-calls.log")
    if not stamps:
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    fd, temporary = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("".join(f"{stamp:.3f}\n" for stamp in stamps))
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def filter_by_size(results, args):
    """Drop results whose best media format exceeds KLIPY_MAX_BYTES.

    Oversized results can never be materialized, so they must not count as
    "unseen" candidates. Otherwise a pool whose last unseen results are all
    oversized is retried on every run and never considered exhausted.
    """
    kept = []
    skipped = 0
    for result in results:
        picked = pick_media(result, args.width, args.max_bytes, args.format)
        if not picked:
            skipped += 1
            continue
        try:
            reported = int(picked[1].get("size"))
        except (TypeError, ValueError):
            reported = None
        if reported is not None and reported > args.max_bytes:
            skipped += 1
            continue
        kept.append(result)
    if skipped:
        debug(f"skipped {skipped} result(s) above the {args.max_bytes} byte limit")
    return kept


def filter_candidates(results, required, optional, strict, optional_fallback=True):
    """Keep results matching the required AND optional tag groups.

    When the required group matches but the optional group does not, the
    optional tags are a preference, not a hard requirement: if
    `optional_fallback` is on (and --strict is not), a GIF that satisfies the
    required tags is used anyway. That still honours "these tags must always
    exist" without dropping to a local image.
    """
    tagged = [
        result for result in results if result_matches(result, required, optional)
    ]
    if tagged:
        return tagged

    if required and optional and optional_fallback and not strict:
        required_only = [
            result for result in results if not split_matches(result, required, [])[1]
        ]
        if required_only:
            warn("no result matched the optional tags; using required-only results")
            return required_only

    if required or strict:
        return []
    warn("no result matched the optional tags; using unfiltered search results")
    return list(results)


def no_match_reason(results, required, optional):
    if required:
        for result in results:
            if not split_matches(result, required, [])[1]:
                if optional:
                    return "no result matched any optional tag: " + ", ".join(optional)
                return "no result matched the required tags: " + ", ".join(required)
        return "no result matched all required tags: " + ", ".join(required)
    return "no result matched the tag whitelist"


def source_key(result):
    queries = result.get("_search_queries") or []
    return queries[0] if queries else "?"


def usage_path(cache_dir):
    return os.path.join(cache_dir, "source-usage.json")


def load_source_usage(cache_dir):
    try:
        with open(usage_path(cache_dir), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    usage = {}
    for key, value in data.items():
        try:
            usage[str(key)] = float(value)
        except (TypeError, ValueError):
            continue
    return usage


def save_source_usage(cache_dir, usage):
    if not usage:
        return
    items = sorted(usage.items(), key=lambda item: item[1], reverse=True)[:50]
    fd, temporary = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(dict(items), handle)
        os.replace(temporary, usage_path(cache_dir))
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def balance_sources(unseen, usage):
    """Order unseen results so the least recently used query comes first.

    One query can return a much denser set than the others (e.g. a specific
    optional tag returns 48 usable GIFs while the base query returns 13).
    Random picking would then show the same query almost every time. Recency
    (not a raw count) makes the sources take turns: a source that has not been
    used for a while goes first, even if it has contributed fewer results so
    far.
    """
    groups = {}
    for result in unseen:
        groups.setdefault(source_key(result), []).append(result)
    if not groups:
        return []

    keys = list(groups)
    random.shuffle(keys)
    keys.sort(key=lambda key: usage.get(key, 0.0))
    for group in groups.values():
        random.shuffle(group)

    ordered = []
    while keys:
        remaining = []
        for key in keys:
            group = groups[key]
            ordered.append(group.pop())
            if group:
                remaining.append(key)
        keys = remaining
    return ordered


def debug_source_counts(results, limit=6):
    if not results:
        return
    counts = Counter(source_key(result) for result in results)
    summary = ", ".join(
        f"{query} ({count})" for query, count in counts.most_common(limit)
    )
    debug(f"usable by query: {summary}")


def write_prefetch_file(path, key, gif_path):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{key}\n{gif_path}\n")
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def materialize(result, args, cache_dir):
    result_id = result.get("id")
    output_path = os.path.abspath(
        os.path.join(cache_dir, f"{safe_id(result_id)}_{args.width}.gif")
    )
    if os.path.isfile(output_path) and os.path.getsize(output_path) > 0:
        debug(f"cache hit: {os.path.basename(output_path)}")
        # Treat the cache as LRU: a reused GIF should outlive one-offs.
        try:
            os.utime(output_path)
        except OSError:
            pass
        return output_path

    picked = pick_media(result, args.width, args.max_bytes, args.format)
    if not picked:
        raise KlipyError("no usable media format")

    format_name, media = picked
    try:
        reported_size = int(media.get("size"))
    except (TypeError, ValueError):
        reported_size = None
    if reported_size is not None and reported_size > args.max_bytes:
        raise KlipyError(
            f"{format_name} is {reported_size} bytes, above the "
            f"{args.max_bytes} byte limit"
        )

    url = media.get("url")
    if not url:
        raise KlipyError(f"{format_name} has no URL")
    # Klipy returns absolute URLs; urljoin also keeps relative test/proxy URLs working.
    url = urllib.parse.urljoin(args.api_base, url)

    debug(
        f"downloading {format_name} ({media_size(media)} bytes, "
        f"{media_width(media)}px wide)"
    )

    download_fd, download_path = tempfile.mkstemp(dir=cache_dir, suffix=".part")
    os.close(download_fd)
    resized_fd, resized_path = tempfile.mkstemp(dir=cache_dir, suffix=".gif")
    os.close(resized_fd)

    try:
        download(url, download_path, args)
        resize_gif_file(download_path, resized_path, args.width)
        if os.path.getsize(resized_path) == 0:
            raise KlipyError("resized GIF is empty")
        os.replace(resized_path, output_path)
    finally:
        for path in (download_path, resized_path):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass

    prune_cache(cache_dir, args.keep)
    return output_path


def search_line(index, result, api_base):
    title = (
        result.get("title")
        or result.get("content_description")
        or result.get("id")
        or "?"
    )
    tags = [str(tag) for tag in (result.get("tags") or [])][:6]
    display = f"{title}  [{' '.join(tags)}]" if tags else title
    display = " ".join(display.split())

    preview = ""
    for name in ("tinygif", "mediumgif", "gif"):
        media = (result.get("media_formats") or {}).get(name) or {}
        if media.get("url"):
            preview = urllib.parse.urljoin(api_base, media["url"])
            break
    return "\t".join([str(index), display, preview, str(result.get("id") or "")])


def save_search_results(path, query, results):
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"query": query, "results": results}, handle)


def prune_previews(directory, keep=100):
    files = [
        os.path.join(directory, name)
        for name in os.listdir(directory)
        if name.endswith(".gif")
    ]
    files.sort(key=lambda path: os.path.getmtime(path), reverse=True)
    for path in files[keep:]:
        try:
            os.unlink(path)
        except OSError:
            pass


def show_preview(path):
    """Return kitty-graphics bytes for fzf's preview window, or None.

    fzf 0.43+ understands the kitty graphics protocol in preview output, so
    icat must write to stdout (not /dev/tty) and use Unicode placeholders.
    This mirrors fzf's own bin/fzf-preview.sh, including the sed pass that
    stops the trailing reset from drawing a scroll indicator.
    """
    kitty = shutil.which("kitty")
    if not kitty:
        return None
    columns = os.environ.get("FZF_PREVIEW_COLUMNS", "80")
    lines = os.environ.get("FZF_PREVIEW_LINES", "24")
    place = f"{columns}x{lines}@0x0"
    command = (
        f"{shlex.quote(kitty)} +kitten icat --clear "
        "--transfer-mode=memory --unicode-placeholder --stdin=no "
        f"--place={shlex.quote(place)} {shlex.quote(path)} "
        "| sed '$d' | sed $'$s/$/\\e[m/'"
    )
    try:
        result = subprocess.run(
            ["bash", "-c", command],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError:
        return None
    if not result.stdout:
        detail = result.stderr.decode("utf-8", "replace").strip()
        if detail:
            debug(f"preview failed: {detail}")
        return None
    return result.stdout


def run_search(args):
    query = (args.search or "").strip()
    if not query:
        warn("empty search query")
        return 2
    if not args.api_key:
        warn("no Klipy API key configured; set KLIPY_API_KEY or put it in config.sh")
        return 2
    if not args.results_file:
        warn("internal error: --results-file is required")
        return 2

    os.makedirs(args.cache_dir, exist_ok=True)
    args.cache_dir = os.path.abspath(args.cache_dir)

    used = len(calls_in_last_hour(args.cache_dir))
    if args.hourly_budget and used + 1 > args.hourly_budget:
        warn(
            f"hourly API budget reached ({used}/{args.hourly_budget}); "
            "cannot search right now"
        )
        return 5

    debug(f"searching {query!r} (limit {args.limit})")
    try:
        results, _cursor = api_search(query, args, randomize=False)
    except KlipyError as exc:
        warn(str(exc))
        return 3
    record_api_calls(args.cache_dir, 1)

    results = results[: args.limit]
    if not results:
        warn(f"no results for {query!r}")
        return 3

    save_search_results(args.results_file, query, results)
    for index, result in enumerate(results):
        print(search_line(index, result, args.api_base))
    return 0


def run_pick(args):
    try:
        with open(args.results_file, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        result = (data.get("results") or [])[args.pick]
    except (OSError, json.JSONDecodeError, IndexError, TypeError):
        warn("invalid search selection")
        return 2

    os.makedirs(args.cache_dir, exist_ok=True)
    args.cache_dir = os.path.abspath(args.cache_dir)
    # Manual searches ignore KLIPY_MAX_BYTES: if you picked it, fetch it.
    args.max_bytes = sys.maxsize
    debug("search mode: ignoring the size limit")

    try:
        path = materialize(result, args, args.cache_dir)
    except KlipyError as exc:
        warn(str(exc))
        return 4

    result_id = str(result.get("id"))
    history = load_history(args.cache_dir)
    save_history(
        args.cache_dir,
        [result_id] + [item for item in history if item != result_id],
    )
    print(path)
    return 0


def run_preview(args):
    fields = (args.preview or "").split("\t")
    if len(fields) < 3:
        return 2
    display = fields[1]
    url = fields[2]
    result_id = fields[3] if len(fields) > 3 else "preview"
    if not url:
        print(display)
        return 0

    os.makedirs(args.cache_dir, exist_ok=True)
    args.cache_dir = os.path.abspath(args.cache_dir)
    # Previews are always fetched, regardless of KLIPY_MAX_BYTES.
    args.max_bytes = sys.maxsize
    directory = os.path.join(args.cache_dir, "previews")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{safe_id(result_id)}.gif")

    if not (os.path.isfile(path) and os.path.getsize(path) > 0):
        fd, temporary = tempfile.mkstemp(dir=directory, suffix=".part")
        os.close(fd)
        try:
            download(url, temporary, args)
            os.replace(temporary, path)
            prune_previews(directory)
        except KlipyError as exc:
            debug(f"preview download failed: {exc}")
            print(display)
            return 0
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    data = show_preview(path)
    if data:
        sys.stdout.buffer.write(data)
        sys.stdout.flush()
    else:
        print(display)
    return 0


def run_preview_file(args):
    """Preview a local file for fzf (--select)."""
    path = args.preview_file
    if not path or not os.path.isfile(path):
        return 2
    data = show_preview(path)
    if data:
        sys.stdout.buffer.write(data)
        sys.stdout.flush()
    else:
        print(os.path.basename(path))
    return 0


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Fetch a random Klipy GIF matching any of the given tags."
    )
    parser.add_argument(
        "--tag",
        action="append",
        default=[],
        metavar="TAG",
        help="optional keyword; at least one must match (OR)",
    )
    parser.add_argument(
        "--tags",
        default="",
        metavar="TAG,TAG",
        help="comma-separated optional keywords (alternative to --tag)",
    )
    parser.add_argument(
        "--require",
        action="append",
        default=[],
        metavar="TAG",
        help="required keyword; every --require tag must match (AND)",
    )
    parser.add_argument(
        "--required",
        default="",
        metavar="TAG,TAG",
        help="comma-separated required keywords (alternative to --require)",
    )
    parser.add_argument(
        "--tag-limit",
        type=int,
        default=2,
        metavar="N",
        help="query at most N optional tags per run, 0 = all (default: 2)",
    )
    parser.add_argument(
        "--width", type=int, default=250, help="target width in pixels (default: 250)"
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("KLIPY_API_KEY", ""),
        help="Klipy API key (default: $KLIPY_API_KEY)",
    )
    parser.add_argument(
        "--api-base",
        default=os.environ.get("KLIPY_API_BASE", DEFAULT_API_BASE),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--content-filter",
        default="high",
        choices=("off", "low", "medium", "high"),
        help="Klipy content safety level (default: high)",
    )
    parser.add_argument("--locale", default="en_US", help="default: en_US")
    parser.add_argument("--country", default="US", help="default: US")
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="results per query, 1-50 (default: 50)",
    )
    parser.add_argument(
        "--format",
        default="auto",
        choices=("auto",) + FORMAT_ORDER,
        help="force a Klipy media format (default: auto)",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=2_000_000,
        help="skip GIFs larger than this (default: 2000000)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=4.0,
        help="network timeout in seconds (default: 4)",
    )
    parser.add_argument(
        "--cache-dir",
        default=os.environ.get("KLIPY_CACHE_DIR")
        or os.path.join(
            os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
            "anime-colorscript",
            "klipy",
        ),
        help="where downloaded GIFs are cached",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=50,
        help="number of cached GIFs to keep (default: 50)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail instead of using unfiltered results when no optional tag matches",
    )
    parser.add_argument(
        "--no-optional-fallback",
        action="store_true",
        help="fail when no optional tag matches, even if the required tags do",
    )
    parser.add_argument(
        "--pool-ttl",
        type=float,
        default=float(os.environ.get("KLIPY_POOL_TTL", 1800)),
        metavar="SECONDS",
        help="reuse cached search results for this long, 0 = always search "
        "(default: 1800)",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=float(os.environ.get("KLIPY_COOLDOWN", 3600)),
        metavar="SECONDS",
        help="skip the API for this long after a quota/rate-limit error "
        "(default: 3600)",
    )
    parser.add_argument(
        "--hourly-budget",
        type=int,
        default=int(os.environ.get("KLIPY_HOURLY_BUDGET", DEFAULT_HOURLY_BUDGET)),
        metavar="N",
        help="stop calling the API after N calls in a rolling hour, 0 = no "
        f"limit (default: {DEFAULT_HOURLY_BUDGET})",
    )
    parser.add_argument(
        "--min-refresh-interval",
        type=float,
        default=float(
            os.environ.get("KLIPY_MIN_REFRESH_INTERVAL", DEFAULT_MIN_REFRESH_INTERVAL)
        ),
        metavar="SECONDS",
        help="never refresh an exhausted pool more often than this "
        f"(default: {DEFAULT_MIN_REFRESH_INTERVAL})",
    )
    parser.add_argument("--debug", action="store_true", help="print progress to stderr")
    parser.add_argument("--prefetch-file", help=argparse.SUPPRESS)
    parser.add_argument("--prefetch-key", default="", help=argparse.SUPPRESS)
    parser.add_argument(
        "--search",
        nargs="?",
        const="",
        default=None,
        metavar="QUERY",
        help="search this query and print fzf-ready results",
    )
    parser.add_argument("--results-file", help=argparse.SUPPRESS)
    parser.add_argument(
        "--pick", type=int, default=None, metavar="INDEX", help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--preview", default=None, metavar="LINE", help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--preview-file", default=None, metavar="PATH", help=argparse.SUPPRESS
    )
    args = parser.parse_args(argv)

    args.limit = max(1, min(50, args.limit))
    args.width = max(1, args.width)
    args.tag_limit = max(0, args.tag_limit)
    args.pool_ttl = max(0.0, args.pool_ttl)
    args.cooldown = max(0.0, args.cooldown)
    args.hourly_budget = max(0, args.hourly_budget)
    args.min_refresh_interval = max(0.0, args.min_refresh_interval)
    args.optional_fallback = not args.no_optional_fallback

    def clean(raw_tags):
        cleaned = []
        for raw in raw_tags:
            tag = raw.strip()
            if tag and tag.casefold() not in {
                existing.casefold() for existing in cleaned
            }:
                cleaned.append(tag)
        return cleaned

    required = clean(args.require + args.required.split(","))
    required_words = {tag.casefold() for tag in required}
    optional = clean(args.tag + args.tags.split(","))
    optional = [tag for tag in optional if tag.casefold() not in required_words]

    args.required = required
    args.tags = optional
    return args


def main(argv=None):
    global DEBUG

    args = parse_args(argv)
    DEBUG = args.debug

    if args.preview_file is not None:
        return run_preview_file(args)
    if args.preview is not None:
        return run_preview(args)
    if args.pick is not None:
        return run_pick(args)
    if args.search is not None:
        return run_search(args)

    if not args.api_key:
        warn("no Klipy API key configured; set KLIPY_API_KEY or put it in config.sh")
        return 2
    if not args.tags and not args.required:
        warn(
            "no tags configured; set KLIPY_TAGS / KLIPY_REQUIRED_TAGS "
            "or use --tags / --required"
        )
        return 2

    os.makedirs(args.cache_dir, exist_ok=True)
    args.cache_dir = os.path.abspath(args.cache_dir)

    _prefetch_lock = None
    if args.prefetch_file:
        _prefetch_lock = acquire_prefetch_lock(args.cache_dir)
        if _prefetch_lock is False:
            debug("another prefetch is already running")
            return 0

    required = args.required
    optional = args.tags
    history = load_history(args.cache_dir)
    seen = {str(item) for item in history}
    rank = {item: index for index, item in enumerate(history)}
    usage = load_source_usage(args.cache_dir)
    prefer_oldest = False

    key = pool_key(args, required + optional)
    pool_results, cursors = load_pool(args.cache_dir, key, args.pool_ttl)

    candidates = []
    recycled = []
    if pool_results is not None:
        filtered = filter_by_size(
            filter_candidates(
                pool_results,
                required,
                optional,
                args.strict,
                args.optional_fallback,
            ),
            args,
        )
        unseen = [result for result in filtered if str(result.get("id")) not in seen]
        debug(
            f"pool: {len(pool_results)} result(s), {len(filtered)} usable, "
            f"{len(unseen)} unseen"
        )
        debug_source_counts(filtered)
        if unseen:
            candidates = unseen
        elif filtered:
            # The pool is used up. Try to refresh it below, but keep these as
            # a fallback if the API is unavailable.
            recycled = filtered
            prefer_oldest = True

    need_refresh = not candidates
    age = pool_age_seconds(args.cache_dir, key)
    too_soon = (
        pool_results is not None and age is not None and age < args.min_refresh_interval
    )

    if need_refresh and too_soon:
        debug(
            f"pool exhausted {age:.0f}s ago; waiting for the "
            f"{args.min_refresh_interval:.0f}s refresh interval"
        )

    if need_refresh and not too_soon:
        remaining = cooldown_remaining(args.cache_dir)
        planned = planned_queries(required, optional, args.tag_limit)
        used = len(calls_in_last_hour(args.cache_dir))

        if remaining:
            warn(
                "Klipy quota/rate limit was hit recently; skipping the API "
                f"for another {int(remaining)}s"
            )
        elif args.hourly_budget and used + planned > args.hourly_budget:
            warn(
                f"hourly API budget reached ({used}/{args.hourly_budget}); "
                "reusing cached results or a local image"
            )
        else:
            queries = build_queries(required, optional, args.tag_limit, args.cache_dir)
            if args.hourly_budget:
                debug(
                    f"API calls in the last hour: {used}/{args.hourly_budget} "
                    f"(this refresh: {planned})"
                )
            debug(f"querying: {', '.join(queries)}")
            results = None
            try:
                results, cursors = gather_results(queries, args, cursors)
            except KlipyError as exc:
                record_api_calls(args.cache_dir, planned)
                if exc.quota:
                    set_cooldown(args.cache_dir, args.cooldown)
                    warn(
                        "Klipy quota/rate limit hit; skipping the API for "
                        f"{int(args.cooldown)}s and using local images"
                    )
                else:
                    warn(str(exc))
            else:
                record_api_calls(args.cache_dir, planned)
                save_pool(args.cache_dir, key, results, cursors)
                if getattr(args, "quota_hit", False):
                    set_cooldown(args.cache_dir, args.cooldown)
                    warn(
                        "Klipy quota/rate limit hit; skipping the API for "
                        f"{int(args.cooldown)}s after this run"
                    )

            if results is not None:
                raw_fresh = filter_candidates(
                    results,
                    required,
                    optional,
                    args.strict,
                    args.optional_fallback,
                )
                fresh = filter_by_size(raw_fresh, args)
                unseen = [
                    result for result in fresh if str(result.get("id")) not in seen
                ]
                debug(
                    f"pool: {len(results)} result(s), {len(fresh)} usable, "
                    f"{len(unseen)} unseen"
                )
                debug_source_counts(fresh)
                if unseen:
                    candidates = unseen
                    prefer_oldest = False
                elif fresh:
                    candidates = fresh
                    prefer_oldest = True
                elif raw_fresh:
                    warn(
                        f"all {len(raw_fresh)} usable result(s) exceed the "
                        f"{args.max_bytes} byte limit"
                    )
                else:
                    warn(no_match_reason(results, required, optional))

    if not candidates:
        if recycled:
            warn("using already-shown results while the API is unavailable")
            candidates = recycled
        else:
            return 3

    if prefer_oldest:
        candidates.sort(
            key=lambda result: rank.get(str(result.get("id")), len(history)),
            reverse=True,
        )
    else:
        candidates = balance_sources(candidates, usage)
    errors = []

    for result in candidates[:MAX_ATTEMPTS]:
        try:
            path = materialize(result, args, args.cache_dir)
        except KlipyError as exc:
            errors.append(str(exc))
            debug(f"skipping {result.get('id')}: {exc}")
            continue

        result_id = str(result.get("id"))
        matched, _missing, optional_hit = split_matches(result, required, optional)
        required_hit = [tag for tag in required if tag in matched]
        debug(f"chosen {result_id}")
        debug(f"  matched required: {', '.join(required_hit) or 'none'}")
        debug(
            "  matched optional: "
            + (", ".join(optional_hit) if optional_hit else "none")
        )
        debug(
            "  found via: "
            + (", ".join(result.get("_search_queries") or []) or "cached pool")
        )
        debug(f"  gif tags: {', '.join(result.get('tags') or []) or 'none'}")
        title = result.get("title") or result.get("content_description") or ""
        if title:
            debug(f"  title: {title}")
        usage[source_key(result)] = time.time()
        save_source_usage(args.cache_dir, usage)
        save_history(
            args.cache_dir,
            [result_id] + [item for item in history if item != result_id],
        )
        if args.prefetch_file:
            write_prefetch_file(args.prefetch_file, args.prefetch_key, path)
        else:
            print(path)
        return 0

    warn(errors[0] if errors else "no GIF could be fetched")
    return 4


if __name__ == "__main__":
    sys.exit(main())
