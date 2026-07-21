#!/usr/bin/env bash
# Quick-and-dirty endpoint timing. Usage: ./bench.sh [base_url]
set -euo pipefail
BASE="${1:-http://localhost:8000}"

hit() {
  local label="$1" url="$2"
  # Warm once, then time 3 runs and report the median-ish (2nd) value.
  curl -s -o /dev/null "$url" || true
  local times=()
  for _ in 1 2 3; do
    t=$(curl -s -o /dev/null -w '%{time_total}' "$url")
    times+=("$t")
  done
  printf '%-40s %ss %ss %ss\n' "$label" "${times[0]}" "${times[1]}" "${times[2]}"
}

echo "== timings (3 runs each) =="
hit "GET /api/posts"                 "$BASE/api/posts"
hit "GET /api/posts?limit=20"        "$BASE/api/posts?limit=20"
hit "GET /api/posts/search?q=the"    "$BASE/api/posts/search?q=the"
hit "GET /api/posts/by-tag/python"   "$BASE/api/posts/by-tag/python"
hit "GET /api/posts/1"               "$BASE/api/posts/1"
hit "GET /api/users/find (email)"    "$BASE/api/users/find?email=user00500@example.com"
hit "GET /api/users/1"               "$BASE/api/users/1"
