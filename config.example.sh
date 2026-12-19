# Copy this file to config.sh and edit it. config.sh is ignored by git, so
# your API key stays local.
#
# NOTE: Google shut down the Tenor API on 2026-06-30. This uses Klipy instead,
# which offers a drop-in, Tenor-compatible v2 API.
#
# Get a free Klipy API key:
#   1. Sign up at https://partner.klipy.com/
#   2. Open https://partner.klipy.com/api-keys
#   3. Add a platform and copy its API key.
# Paste it below, or export KLIPY_API_KEY in your shell instead.

KLIPY_API_KEY="${KLIPY_API_KEY:-}"

# Tags that EVERY fetched GIF must match (AND). Leave empty to skip this
# check. This is the "always has to be there" group.
KLIPY_REQUIRED_TAGS=(anime)

# Tags where at least ONE has to match (OR). Leave empty to only use the
# required tags. With the two groups above, a GIF must be tagged anime and be
# either happy, sad or cute.
KLIPY_TAGS=(happy sad cute)

# Content safety level: off | low | medium | high
KLIPY_CONTENT_FILTER="high"

# Search locale/country used by the API.
KLIPY_LOCALE="en_US"
KLIPY_COUNTRY="US"

# Media format: auto | tinygif | mediumgif | gif
# auto picks the smallest format that is close to TARGET_WIDTH.
KLIPY_FORMAT="auto"

# How many optional tags are added to a refresh. Required tags are always
# included. 0 = use every optional tag. The optional tags rotate through the
# list, so each refresh uses different ones instead of repeating a random pick.
#
# Queries combine the groups, e.g. "anime girl" and "anime girl happy", so
# each refresh targets the intersection instead of searching tags separately.
KLIPY_TAG_LIMIT=2

# Results requested per query (1-50). Also the number of results shown by
# --search. 50 costs the same number of API calls as 20, just a slightly
# bigger response.
KLIPY_LIMIT=50

# Skip GIFs larger than this (in bytes). Smaller files load much faster.
# Ignored in --search mode, so a GIF you pick there is always fetched.
KLIPY_MAX_BYTES=2000000

# Maximum age of cached search results. The pool is normally refreshed as
# soon as the current results have all been shown; this is just a safety net.
# 0 = never reuse search results (search on every run).
KLIPY_POOL_TTL=1800

# Stop calling the API after this many calls in a rolling hour. When the
# budget is gone the script reuses the pool and cached GIFs. 0 = no limit
# (the API's own quota/429 handling is still active).
KLIPY_HOURLY_BUDGET=100

# When a pool runs out of unseen GIFs, refresh it only if it is at least this
# old. Prevents a burst of runs from spending the whole hourly budget at once.
# 0 = refresh immediately whenever the pool is exhausted.
KLIPY_MIN_REFRESH_INTERVAL=30

# After a quota/rate-limit error, skip the API for this many seconds and use
# cached/local images instead of retrying on every run.
KLIPY_COOLDOWN=3600

# When the required tags match but no optional tag does, still show a GIF that
# has all the required tags instead of falling back to a local image. Set to 0
# to fail (and use local images) whenever the optional group has no match.
KLIPY_OPTIONAL_FALLBACK=1

# How many downloaded GIFs to keep in the cache.
KLIPY_KEEP=50

# Network timeout in seconds.
KLIPY_TIMEOUT=4

# Download the next GIF in the background after showing one, so the next
# run is instant. Set to 0 to disable.
KLIPY_PREFETCH=1

# Width that fetched GIFs are resized to.
TARGET_WIDTH=250

# Also use cached GIFs when there is no network / no API key.
USE_KLIPY_CACHE_OFFLINE=1

# Optional: point at another Tenor-compatible endpoint (mostly for testing).
# KLIPY_API_BASE="https://api.klipy.com/v2"
