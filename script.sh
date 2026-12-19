#!/bin/bash

# Display a random anime image. When a Klipy API key is configured and the
# network is reachable, a random GIF matching your tag whitelist is fetched
# instead. Falls back to the local images in resized/ when that fails.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_DIR="$SCRIPT_DIR/resized"

# --- defaults (config.sh and environment can override these) -----------------

KLIPY_API_KEY="${KLIPY_API_KEY:-}"
KLIPY_TAGS=()
KLIPY_REQUIRED_TAGS=()
KLIPY_CONTENT_FILTER="${KLIPY_CONTENT_FILTER:-high}"
KLIPY_LOCALE="${KLIPY_LOCALE:-en_US}"
KLIPY_COUNTRY="${KLIPY_COUNTRY:-US}"
KLIPY_FORMAT="${KLIPY_FORMAT:-auto}"
KLIPY_KEEP="${KLIPY_KEEP:-50}"
KLIPY_TIMEOUT="${KLIPY_TIMEOUT:-4}"
KLIPY_LIMIT="${KLIPY_LIMIT:-50}"
KLIPY_TAG_LIMIT="${KLIPY_TAG_LIMIT:-2}"
KLIPY_MAX_BYTES="${KLIPY_MAX_BYTES:-2000000}"
KLIPY_PREFETCH="${KLIPY_PREFETCH:-1}"
KLIPY_POOL_TTL="${KLIPY_POOL_TTL:-1800}"
KLIPY_COOLDOWN="${KLIPY_COOLDOWN:-3600}"
KLIPY_HOURLY_BUDGET="${KLIPY_HOURLY_BUDGET:-100}"
KLIPY_MIN_REFRESH_INTERVAL="${KLIPY_MIN_REFRESH_INTERVAL:-30}"
KLIPY_OPTIONAL_FALLBACK="${KLIPY_OPTIONAL_FALLBACK:-1}"
TARGET_WIDTH="${TARGET_WIDTH:-250}"
USE_KLIPY_CACHE_OFFLINE="${USE_KLIPY_CACHE_OFFLINE:-1}"

KLIPY_CACHE_DIR="${KLIPY_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/anime-colorscript/klipy}"

CONFIG_FILE="${ANIME_COLORSCRIPT_CONFIG:-$SCRIPT_DIR/config.sh}"
if [ -f "$CONFIG_FILE" ]; then
  # shellcheck source=/dev/null
  source "$CONFIG_FILE"
fi

READY_FILE="$KLIPY_CACHE_DIR/next"

# --- helpers -----------------------------------------------------------------

show_image() {
  kitty +kitten icat --align left "$1"
}

debug() {
  [ "${ANIME_DEBUG:-0}" = "1" ] || return 0
  printf '[script] %s\n' "$*" >&2
}

collect_local_images() {
  local -a files=()
  shopt -s nullglob
  files+=("$IMAGE_DIR"/*.{jpg,jpeg,png,gif,bmp,webp})
  if [ "$USE_KLIPY_CACHE_OFFLINE" = "1" ] && [ -d "$KLIPY_CACHE_DIR" ]; then
    files+=("$KLIPY_CACHE_DIR"/*.gif)
  fi
  [ ${#files[@]} -gt 0 ] && printf '%s\n' "${files[@]}"
}

show_random_local() {
  local -a files=()
  mapfile -t files < <(collect_local_images)

  if [ ${#files[@]} -eq 0 ]; then
    echo "No local images found in $IMAGE_DIR" >&2
    return 1
  fi

  local pick
  pick="$(printf '%s\n' "${files[@]}" | shuf -n 1)"
  debug "using local image: $pick"
  show_image "$pick"
}

show_fzf_image() {
  local -a files=()
  mapfile -t files < <(collect_local_images)

  if [ ${#files[@]} -eq 0 ]; then
    echo "No local images found in $IMAGE_DIR" >&2
    return 1
  fi

  local preview_cmd
  preview_cmd="python3 $(printf '%q' "$SCRIPT_DIR/klipy.py") --preview-file {}"
  if [ "${ANIME_DEBUG:-0}" = "1" ]; then
    preview_cmd+=" --debug"
  fi

  local selected
  selected="$(
    printf '%s\n' "${files[@]}" |
      fzf --prompt="Select an image: " --delimiter=/ --with-nth=-1 \
        --preview "$preview_cmd" --preview-window='right:60%:wrap'
  )"

  if [ -n "$selected" ]; then
    show_image "$selected"
  else
    show_random_local
  fi
}

pick_search_query() {
  local -a lines=()
  mapfile -t lines < <(
    {
      printf '%s\n' "${requested_required[@]}"
      printf '%s\n' "${requested_tags[@]}"
    } | awk 'NF && !seen[tolower($0)]++' |
      fzf --multi --print-query \
        --prompt="GIF search> " \
        --header="Type to filter, Tab to select tags, Enter to search"
  )

  [ ${#lines[@]} -gt 0 ] || return 1

  local query="${lines[0]}"
  local tag
  for tag in "${lines[@]:1}"; do
    [ -n "$tag" ] || continue
    query="$query $tag"
  done
  query="$(printf '%s' "$query" | awk '{for (i = 1; i <= NF; i++) { k = tolower($i); if (!seen[k]++) printf "%s%s", (n++ ? " " : ""), $i }}')"
  [ -n "$query" ] || return 1
  printf '%s\n' "$query"
}

show_search_results() {
  local query="$1"
  local results_file tsv error_file
  results_file="$(mktemp)"
  tsv="$(mktemp)"
  error_file="$(mktemp)"

  local -a search_cmd=(
    python3 "$SCRIPT_DIR/klipy.py"
    --search "$query"
    --results-file "$results_file"
    --api-key "$KLIPY_API_KEY"
    --cache-dir "$KLIPY_CACHE_DIR"
    --content-filter "$KLIPY_CONTENT_FILTER"
    --locale "$KLIPY_LOCALE"
    --country "$KLIPY_COUNTRY"
    --limit "$KLIPY_LIMIT"
    --timeout "$KLIPY_TIMEOUT"
    --max-bytes "$KLIPY_MAX_BYTES"
    --hourly-budget "$KLIPY_HOURLY_BUDGET"
  )
  if [ "${ANIME_DEBUG:-0}" = "1" ]; then
    search_cmd+=(--debug)
  fi
  if [ -n "${KLIPY_API_BASE:-}" ]; then
    search_cmd+=(--api-base "$KLIPY_API_BASE")
  fi

  if ! "${search_cmd[@]}" >"$tsv" 2>"$error_file"; then
    sed 's/^/  /' "$error_file" >&2
    rm -f "$results_file" "$tsv" "$error_file"
    return 1
  fi

  if [ "${ANIME_DEBUG:-0}" = "1" ] && [ -s "$error_file" ]; then
    sed 's/^/  /' "$error_file" >&2
  fi

  if [ ! -s "$tsv" ]; then
    echo "No GIFs found for: $query" >&2
    rm -f "$results_file" "$tsv" "$error_file"
    return 1
  fi

  local preview_cmd
  preview_cmd="python3 $(printf '%q' "$SCRIPT_DIR/klipy.py") --preview {} --cache-dir $(printf '%q' "$KLIPY_CACHE_DIR") --timeout $(printf '%q' "$KLIPY_TIMEOUT") --max-bytes $(printf '%q' "$KLIPY_MAX_BYTES")"
  if [ "${ANIME_DEBUG:-0}" = "1" ]; then
    preview_cmd+=" --debug"
  fi

  local selected
  selected="$(
    fzf --delimiter=$'\t' --with-nth=2 \
      --prompt="GIFs for \"$query\"> " \
      --preview "$preview_cmd" \
      --preview-window='right:60%:wrap' \
      <"$tsv"
  )"

  if [ -z "$selected" ]; then
    rm -f "$results_file" "$tsv" "$error_file"
    return 1
  fi

  local index path
  index="${selected%%$'\t'*}"
  local -a pick_cmd=(
    python3 "$SCRIPT_DIR/klipy.py"
    --pick "$index"
    --results-file "$results_file"
    --width "$TARGET_WIDTH"
    --cache-dir "$KLIPY_CACHE_DIR"
    --keep "$KLIPY_KEEP"
    --max-bytes "$KLIPY_MAX_BYTES"
    --timeout "$KLIPY_TIMEOUT"
    --format "$KLIPY_FORMAT"
  )
  if [ -n "${KLIPY_API_BASE:-}" ]; then
    pick_cmd+=(--api-base "$KLIPY_API_BASE")
  fi
  if [ "${ANIME_DEBUG:-0}" = "1" ]; then
    pick_cmd+=(--debug)
  fi

  path="$("${pick_cmd[@]}" 2>"$error_file")"
  if [ "${ANIME_DEBUG:-0}" = "1" ] && [ -s "$error_file" ]; then
    sed 's/^/  /' "$error_file" >&2
  fi
  if [ -n "$path" ] && [ -f "$path" ]; then
    rm -f "$results_file" "$tsv" "$error_file"
    show_image "$path"
    return 0
  fi

  sed 's/^/  /' "$error_file" >&2
  rm -f "$results_file" "$tsv" "$error_file"
  return 1
}

config_tag_list() {
  # Print the tags of a config variable, one per line. Accepts either an
  # array (KLIPY_TAGS=(a b)) or a comma-separated string (KLIPY_TAGS="a,b").
  # Commas are always split: a scalar assigned to an already-declared array
  # lands in element 0, and tags never contain commas anyway.
  local name="$1"
  local -n value="$name"
  printf '%s\n' "${value[@]}" | tr ',' '\n'
}

add_tag_args() {
  # add_tag_args ARGS_VAR KEY_VAR FLAG tag...
  local -n args_ref="$1"
  local -n key_ref="$2"
  local flag="$3"
  shift 3

  local tag
  for tag in "$@"; do
    tag="${tag#"${tag%%[![:space:]]*}"}"
    tag="${tag%"${tag##*[![:space:]]}"}"
    [ -n "$tag" ] || continue
    args_ref+=("$flag" "$tag")
    key_ref+="$tag,"
  done
}

build_klipy_command() {
  klipy_command=(
    python3 "$SCRIPT_DIR/klipy.py"
    --width "$TARGET_WIDTH"
    --api-key "$KLIPY_API_KEY"
    --cache-dir "$KLIPY_CACHE_DIR"
    --content-filter "$KLIPY_CONTENT_FILTER"
    --locale "$KLIPY_LOCALE"
    --country "$KLIPY_COUNTRY"
    --format "$KLIPY_FORMAT"
    --keep "$KLIPY_KEEP"
    --timeout "$KLIPY_TIMEOUT"
    --limit "$KLIPY_LIMIT"
    --tag-limit "$KLIPY_TAG_LIMIT"
    --max-bytes "$KLIPY_MAX_BYTES"
    --pool-ttl "$KLIPY_POOL_TTL"
    --cooldown "$KLIPY_COOLDOWN"
    --hourly-budget "$KLIPY_HOURLY_BUDGET"
    --min-refresh-interval "$KLIPY_MIN_REFRESH_INTERVAL"
  )

  if [ "${ANIME_DEBUG:-0}" = "1" ]; then
    klipy_command+=(--debug)
  fi
  if [ "${KLIPY_OPTIONAL_FALLBACK:-1}" != "1" ]; then
    klipy_command+=(--no-optional-fallback)
  fi
  if [ -n "${KLIPY_API_BASE:-}" ]; then
    klipy_command+=(--api-base "$KLIPY_API_BASE")
  fi
  klipy_command+=("${required_args[@]}")
  klipy_command+=("${tag_args[@]}")
}

show_klipy_image() {
  local verbose="${1:-0}"
  local output error_file

  build_klipy_command
  debug "fetching a GIF (cached pool or API)"
  error_file="$(mktemp)"
  output="$("${klipy_command[@]}" 2>"$error_file")"

  if { [ "$verbose" = "1" ] || [ "${ANIME_DEBUG:-0}" = "1" ]; } && [ -s "$error_file" ]; then
    sed 's/^/  /' "$error_file" >&2
  fi

  if [ -n "$output" ] && [ -f "$output" ]; then
    rm -f "$error_file"
    show_image "$output"
    return 0
  fi

  rm -f "$error_file"
  return 1
}

show_ready_gif() {
  [ -f "$READY_FILE" ] || return 1

  local key path
  {
    IFS=$'\t' read -r key || return 1
    IFS= read -r path || return 1
  } <"$READY_FILE"

  if [ "$key" != "$READY_KEY" ] || [ -z "$path" ] || [ ! -f "$path" ]; then
    debug "ignoring prefetched GIF: key or file does not match"
    rm -f "$READY_FILE"
    return 1
  fi

  debug "using prefetched GIF (no API call): $path"
  rm -f "$READY_FILE"
  show_image "$path"
}

prefetch_next() {
  [ "${KLIPY_PREFETCH:-1}" = "1" ] || return 0
  [ -n "$KLIPY_API_KEY" ] || return 0
  if [ ${#tag_args[@]} -eq 0 ] && [ ${#required_args[@]} -eq 0 ]; then
    return 0
  fi

  build_klipy_command
  klipy_command+=(--prefetch-file "$READY_FILE" --prefetch-key "$READY_KEY")

  local prefetch_log="/dev/null"
  if [ "${ANIME_DEBUG:-0}" = "1" ]; then
    mkdir -p "$KLIPY_CACHE_DIR" 2>/dev/null
    prefetch_log="$KLIPY_CACHE_DIR/prefetch.log"
    debug "prefetching the next GIF in the background (log: $prefetch_log)"
  fi

  # Detach so the script can exit while the next GIF downloads.
  if command -v setsid >/dev/null 2>&1; then
    setsid "${klipy_command[@]}" </dev/null >/dev/null 2>"$prefetch_log" &
  else
    nohup "${klipy_command[@]}" </dev/null >/dev/null 2>"$prefetch_log" &
  fi
}

usage() {
  cat <<'EOF'
Usage: script.sh [OPTIONS]

Modes:
  -r, --random    online GIF if possible, otherwise a local image (default)
  -l, --local     random local image only
  -o, --online    random Klipy GIF only (no local fallback)
  -f, --select    pick a local image with fzf
  -s, --search    search Klipy and pick a GIF from the results with fzf

Options:
  -t, --tags LIST      optional keywords, at least one must match (OR)
  -R, --required LIST  keywords that must all match (AND)
  -w, --width N        resize Klipy GIFs to N pixels wide (default: 250)
  -h, --help           show this help

Search mode:
  ./script.sh --search              pick tags in fzf, then pick a GIF
  ./script.sh --search "anime girl" search that text directly

Configuration: copy config.example.sh to config.sh and add your Klipy API key.
EOF
}

# --- arguments ---------------------------------------------------------------

mode="random"
cli_tags=""
cli_required=""
cli_search=""

while [ $# -gt 0 ]; do
  case "$1" in
  -r | --random) mode="random" ;;
  -l | --local) mode="local" ;;
  -o | --online) mode="online" ;;
  -f | --select) mode="select" ;;
  -s | --search)
    mode="search"
    while [ $# -gt 1 ] && [ "${2#-}" = "$2" ]; do
      shift
      if [ -n "$cli_search" ]; then
        cli_search="$cli_search $1"
      else
        cli_search="$1"
      fi
    done
    ;;
  -t | --tags)
    shift
    cli_tags="${1:-}"
    ;;
  -R | --required)
    shift
    cli_required="${1:-}"
    ;;
  -w | --width)
    shift
    TARGET_WIDTH="${1:-$TARGET_WIDTH}"
    ;;
  -h | --help)
    usage
    exit 0
    ;;
  *)
    echo "Unknown option: $1" >&2
    usage >&2
    exit 2
    ;;
  esac
  shift
done

# Build --require / --tag arguments from the config arrays or CLI overrides.
tag_args=()
tags_key=""
required_args=()
required_key=""

requested_tags=()
if [ -n "$cli_tags" ]; then
  IFS=',' read -r -a requested_tags <<<"$cli_tags"
else
  mapfile -t requested_tags < <(config_tag_list KLIPY_TAGS)
fi

requested_required=()
if [ -n "$cli_required" ]; then
  IFS=',' read -r -a requested_required <<<"$cli_required"
else
  mapfile -t requested_required < <(config_tag_list KLIPY_REQUIRED_TAGS)
fi

add_tag_args tag_args tags_key --tag "${requested_tags[@]}"
add_tag_args required_args required_key --require "${requested_required[@]}"

READY_KEY="${required_key}|${tags_key}|${TARGET_WIDTH}|${KLIPY_CONTENT_FILTER}|${KLIPY_FORMAT}"

# --- run ---------------------------------------------------------------------

case "$mode" in
select)
  show_fzf_image
  ;;
local)
  show_random_local
  ;;
search)
  if [ -z "$KLIPY_API_KEY" ]; then
    echo "No Klipy API key. Set KLIPY_API_KEY or configure config.sh." >&2
    exit 1
  fi
  search_query="$cli_search"
  if [ -z "$search_query" ]; then
    search_query="$(pick_search_query)" || {
      echo "No search query." >&2
      exit 1
    }
  fi
  show_search_results "$search_query" || exit 1
  ;;
online)
  if [ -z "$KLIPY_API_KEY" ]; then
    echo "No Klipy API key. Set KLIPY_API_KEY or configure config.sh." >&2
    exit 1
  fi
  if [ ${#tag_args[@]} -eq 0 ] && [ ${#required_args[@]} -eq 0 ]; then
    echo "No tags configured. Set KLIPY_TAGS / KLIPY_REQUIRED_TAGS or use --tags / --required." >&2
    exit 1
  fi
  if show_ready_gif; then
    prefetch_next
    exit 0
  fi
  show_klipy_image 1 || exit 1
  prefetch_next
  ;;
random)
  if [ -n "$KLIPY_API_KEY" ] &&
    { [ ${#tag_args[@]} -gt 0 ] || [ ${#required_args[@]} -gt 0 ]; }; then
    if show_ready_gif; then
      prefetch_next
      exit 0
    fi
    if show_klipy_image; then
      prefetch_next
      exit 0
    fi
  else
    debug "no API key or tags configured; using local images"
  fi
  show_random_local
  ;;
esac
