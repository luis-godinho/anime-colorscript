# anime-colorscript

Shows a random anime image in the terminal with `kitty +kitten icat`.

By default it picks a random file from `resized/`. If you configure a
[Klipy](https://klipy.com/) API key and tags, it instead fetches a random GIF
matching your tags, resizes it, and shows that. When the network or the API is
unavailable it falls back to the local images (and previously cached GIFs).

> **Why Klipy and not Tenor?** Google shut down the Tenor API on 2026-06-30.
> Klipy provides a drop-in, Tenor-compatible v2 API (same request and response
> shape), so this script uses that endpoint by default. If you point
> `KLIPY_API_BASE` at another Tenor-compatible service, it will work with that
> too.

## Setup

1. Get a free Klipy API key:
   - Sign up at <https://partner.klipy.com/>.
   - Open <https://partner.klipy.com/api-keys>, add a platform, and copy the
     API key.
2. Copy the example config and add your key:

   ```sh
   cp config.example.sh config.sh
   $EDITOR config.sh
   ```

3. Pick your tags. `KLIPY_REQUIRED_TAGS` must all match (AND); `KLIPY_TAGS`
   needs at least one match (OR).

   ```sh
   KLIPY_REQUIRED_TAGS=(anime)   # every GIF must be anime
   KLIPY_TAGS=(happy sad cute)   # and happy, sad or cute
   ```

4. Run it:

   ```sh
   ./script.sh
   ```

## Usage

```sh
./script.sh                     # online GIF if possible, local image otherwise
./script.sh --local             # random local image only
./script.sh --online            # online only, no fallback
./script.sh --select            # pick a local image with fzf (with previews)
./script.sh --search            # pick tags in fzf, then pick a GIF
./script.sh --search "anime girl"  # search that text directly
./script.sh --required "anime"  # override required tags for one run
./script.sh --tags "cat,dog"    # override optional tags for one run
./script.sh --width 300         # resize fetched GIFs to 300px wide
```

## Search mode

`--search` turns the script into a small GIF browser:

1. With no query, fzf opens over your configured required and optional tags.
   Type to filter, Tab to mark one or more, Enter to search. The text you
   type is used too, so you can search for something that isn't in the list.
2. With a query, that text is searched directly. Multiple words are joined:
   `--search anime girl` is the same as `--search "anime girl"`.

The API returns up to `KLIPY_LIMIT` results (default 50) in relevance order.
fzf shows the title and tags, and the preview pane renders the result's
`tinygif` with kitty; if that isn't possible, the title is printed instead.
Picking a result downloads and resizes it like the normal mode, adds it to the
history, and displays it.

A search costs one API call and counts toward `KLIPY_HOURLY_BUDGET`. Previews
are cached in `<cache>/previews` and capped at the 100 most recent.
`KLIPY_MAX_BYTES` is ignored in search mode: a large GIF you explicitly
picked is still downloaded and resized.

## How the tags work

There are two groups:

- **Required** (`KLIPY_REQUIRED_TAGS`, `--required`): a GIF must match
  **every** one of them.
- **Optional** (`KLIPY_TAGS`, `--tags`): a GIF must match **at least one** of
  them.

So `KLIPY_REQUIRED_TAGS=(anime)` + `KLIPY_TAGS=(happy sad cute)` means "anime,
and either happy, sad or cute". If the optional group is empty, only the
required tags are checked. If the required group is empty, this is the plain
OR whitelist.

Queries combine the groups instead of searching each tag on its own. With
required `(anime girl)` and optional `(happy sad cute)` a refresh asks the API
for `anime girl` and for `anime girl happy`, `anime girl sad`, etc. (a few
optional tags per refresh, controlled by `KLIPY_TAG_LIMIT`). Searching
`anime`, `girl` and `happy` separately produces three disjoint result sets, so
almost nothing survives the AND check; the combined queries are dense.

Every merged result is still checked against its tags, title and description.
When required tags are set they are always enforced; the script never falls
back to an unfiltered GIF that is missing one of them. Optional tags fall back
to unfiltered results unless you pass `--strict`.

### When the required tags match but no optional tag does

The optional tags are treated as a preference, not a hard requirement: the
script uses a GIF that has **all** the required tags and prints a note to
stderr. Set `KLIPY_OPTIONAL_FALLBACK=0` to refuse those and fall back to local
images instead (`klipy.py --strict` does the same when you call it directly).

GIFs are downloaded on demand, resized to `TARGET_WIDTH` (default 250px), and
cached in `${XDG_CACHE_HOME:-~/.cache}/anime-colorscript/klipy`. The newest
`KLIPY_KEEP` files are kept; recently shown GIFs are avoided via `history.txt`
in the same directory.

The cache maintains itself:

- downloaded GIFs are pruned to `KLIPY_KEEP` (default 50) after each new
  download; a GIF that gets reused has its timestamp touched, so eviction
  drops genuinely unused files first,
- search pools are capped at the 20 most recent files,
- tag-rotation cursors are capped at the 20 most recent files,
- search previews are capped at the 100 most recent files,
- `history.txt` is capped at 200 entries,
- `source-usage.json` keeps the last-used time of at most 50 queries,
- the hourly API call log is compacted on downloads and the expired cooldown
  file is deleted on the next run,
- `prefetch.log` is overwritten on each background prefetch (debug only),
- temp files left by an interrupted download/resize are removed after an
  hour (the 0-byte `prefetch.lock` and the small `next` ready file are kept
  on purpose).

## API calls and quotas

The cache is a rolling discovery loop rather than a fixed 30-minute cache:

- A refresh fetches one page per query, using `KLIPY_LIMIT` results each
  (default 50). Results are reused with **zero** API calls until they have all
  been shown.
- When the pool runs out of unseen GIFs, it is refreshed. The next refresh
  also passes the API's `next` cursor back as `pos`, so it fetches the next
  page instead of the same top results. When a query runs out of pages it
  starts over from page 1.
- Optional tags are rotated with a persisted cursor instead of sampled
  randomly, so every optional tag gets a turn and consecutive refreshes use
  different ones.
- Results are ordered by the least recently used source query, so one dense
  query (for example `anime girl vtuber`) doesn't dominate just because it
  returned more usable GIFs. `ANIME_DEBUG=1` shows the split.
- `KLIPY_MIN_REFRESH_INTERVAL` (default 30 s) prevents a burst of runs from
  refreshing repeatedly; in that window the least recently shown GIF is
  reused.
- `KLIPY_HOURLY_BUDGET` (default 100) counts API calls in a rolling hour and
  stops refreshing when the budget is gone, so you never trip the API limit
  unexpectedly. `0` disables the local budget.
- The background prefetch follows the same rules, so it can refresh ahead of
  you when the pool is dry — or cost nothing when it isn't.
- If the API answers with a quota/rate-limit error (HTTP 429, or a message
  about quota/limits), the script writes a cooldown marker and uses cached
  results immediately. For the next `KLIPY_COOLDOWN` seconds (default 1 h) it
  skips the API entirely.

When calls are unavailable — budget gone, quota hit, key invalid, network
down — `./script.sh` reuses the pool, then cached GIFs, then `resized/`.
`--online` still fails loudly instead of falling back, which is useful for
diagnosing.

Run with `ANIME_DEBUG=1 ./script.sh` to print a `[script]` line for every run
(local image, prefetched GIF, or fetching), then from the fetcher: the optional
tags selected for this refresh, the exact queries, per-query result counts,
pool stats (results / usable / unseen), the hourly call count, and — for the
GIF that was chosen — which required and optional tags matched, which query
found it, its tags and its title. The background prefetch writes the same
detail to `<cache>/prefetch.log`.

## Speed

- Only the smallest usable media format is downloaded (usually `tinygif`,
  around 220px / a few hundred KB), and anything over `KLIPY_MAX_BYTES`
  (default 2 MB) is skipped.
- At most `KLIPY_TAG_LIMIT` optional tags are added to a refresh (default 2),
  with `KLIPY_LIMIT` results per query (default 50). API responses are
  gzip-compressed.
- Search results are reused with zero API calls until they have all been
  shown, so most runs make no API call at all.
- After showing a GIF, the next one is fetched in the background
  (`KLIPY_PREFETCH=1`). The following run reads that ready file and is
  essentially instant.
- If it is still slow, set `KLIPY_FORMAT="tinygif"` or lower `TARGET_WIDTH`.

## Requirements

- `bash`, `python3`, `kitty`
- `fzf` for `--select` and `--search` (0.43+ for image previews; older
  versions still list results but show the title instead of the GIF)
- Pillow (`python3 -c "import PIL"`) or ImageMagick (`magick`/`convert`) for
  resizing fetched GIFs. `resize.py` uses Pillow.

## resize.py

The original helper still works as before:

```sh
python3 resize.py /path/to/images
```

It resizes images into `resized/`, preserving GIF frame durations and loops.
