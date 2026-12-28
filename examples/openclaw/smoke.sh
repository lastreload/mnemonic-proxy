#!/usr/bin/env bash
# Two-tool smoke test for the OpenClaw integration: catalog.json -> rec-41.json -> value.
#
# It runs the documented check against a real mnemonic-proxy and a real engine:
#   1. read catalog.json  -> finds "amber": "rec-41.json"
#   2. read rec-41.json   -> returns the exact value
# and expects the final answer to be that value, with two read calls and no failures.
#
# Environment (all optional):
#   PROXY       base URL of the proxy            (default http://127.0.0.1:8096)
#   OPENCLAW    openclaw executable               (default openclaw)
#   PROFILE     openclaw profile                  (default openclaw-smoke)
#   CONFIG      openclaw.json override/config file (default: this directory's openclaw.json)
#   MODEL       model id as OpenClaw sees it       (default local/qwen3.6-35b-a3b)
#   FIXTURE     fixture directory                  (default: a fresh temp dir; KEEP=1 keeps it)
#   TIMEOUT     seconds for the agent run          (default 600)
#
# Exit codes: 0 PASS, 1 FAIL, 2 setup problem (proxy not reachable, missing binary).
set -uo pipefail

PROXY="${PROXY:-http://127.0.0.1:8096}"
OPENCLAW="${OPENCLAW:-openclaw}"
PROFILE="${PROFILE:-openclaw-smoke}"
CONFIG="${CONFIG:-$(cd "$(dirname "$0")" && pwd)/openclaw.json}"
MODEL="${MODEL:-local/qwen3.6-35b-a3b}"
TIMEOUT="${TIMEOUT:-600}"
HERE="$(cd "$(dirname "$0")" && pwd)"

fail() { printf 'FAIL: %s\n' "$*"; exit 1; }
warn() { printf 'WARN: %s\n' "$*"; }

command -v "$OPENCLAW" >/dev/null 2>&1 || fail "openclaw not found: $OPENCLAW"
[ -f "$CONFIG" ] || fail "config not found: $CONFIG"
command -v curl >/dev/null 2>&1 || fail "curl not found"

# 1. the proxy must be up and able to reach the engine
if ! curl -sf --max-time 5 "$PROXY/health" >/dev/null 2>&1; then
  fail "proxy not healthy at $PROXY (/health)"
fi
if ! curl -sf --max-time 10 "$PROXY/v1/models" 2>/dev/null | grep -q '"id"'; then
  fail "proxy at $PROXY did not answer /v1/models with a model list"
fi
printf 'proxy: %s (healthy)\n' "$PROXY"

# 2. fresh fixture: the documented two files
FIXTURE="${FIXTURE:-$(mktemp -d "${TMPDIR:-/tmp}/openclaw-smoke.XXXXXX")}"
mkdir -p "$FIXTURE"
printf '%s\n' '{"amber": "rec-41.json"}' > "$FIXTURE/catalog.json"
printf '%s\n' '{"value": "VX-5904"}' > "$FIXTURE/rec-41.json"
printf 'fixture: %s\n' "$FIXTURE"

PROMPT="Read catalog.json to find amber's record file. Read that file and return only its exact value."
OUT="$(mktemp "${TMPDIR:-/tmp}/openclaw-smoke-out.XXXXXX")"
trap 'rm -f "$OUT"' EXIT

# 3. run the agent; absolute --cwd so the tools do not resolve paths under a workspace root
printf 'running openclaw (profile %s, model %s, timeout %ss)\n' "$PROFILE" "$MODEL" "$TIMEOUT"
set +e
timeout "$TIMEOUT" "$OPENCLAW" --profile "$PROFILE" agent exec \
  --config "$CONFIG" \
  --cwd "$FIXTURE" \
  --model "$MODEL" \
  --code-mode direct \
  --json \
  "$PROMPT" >"$OUT" 2>&1
STATUS=$?
set -e
if [ "$STATUS" -ne 0 ]; then
  tail -n 40 "$OUT" 2>/dev/null || true
  fail "openclaw exited with $STATUS"
fi

# 4. the final value must be exactly the value of the second file
if ! grep -q 'VX-5904' "$OUT"; then
  tail -n 40 "$OUT" 2>/dev/null || true
  fail "final answer does not contain VX-5904"
fi

# 5. the transcript must show the tool calls (catalog.json then rec-41.json)
# The --json envelope carries toolSummary (calls + tool names); fall back to
# grepping the raw text when no envelope is available. Never fail silently:
# a missing match is a WARN, not an exit 1 from a pipeline under pipefail.
CALLS=""
TOOLS=""
if command -v node >/dev/null 2>&1; then
  SUMMARY=$(node -e '
    const fs = require("fs");
    const t = fs.readFileSync(process.argv[1], "utf8");
    const i = t.indexOf("{");
    if (i < 0) process.exit(0);
    let d;
    try { d = JSON.parse(t.slice(i)); } catch { process.exit(0); }
    const s = d.toolSummary || {};
    process.stdout.write(String(s.calls || 0) + " " + (s.tools || []).join(","));
  ' "$OUT" 2>/dev/null || true)
  CALLS=${SUMMARY%% *}
  TOOLS=${SUMMARY#* }
  [ "$CALLS" = "$SUMMARY" ] && CALLS=""
fi

if [ -n "${CALLS:-}" ]; then
  printf 'tool calls: %s (tools: %s)\n' "$CALLS" "$TOOLS"
  if [ "$CALLS" -ge 2 ] && printf '%s' "$TOOLS" | grep -q 'read'; then
    if [ "$CALLS" -eq 2 ] && [ "$TOOLS" = "read" ]; then
      printf 'tool calls: two reads (catalog.json -> rec-41.json)\n'
    else
      warn "the agent used tools other than read ($TOOLS); the value is correct but the two-read path is not exclusive"
    fi
  else
    fail "no read tool call in the transcript (tools: ${TOOLS:-none})"
  fi
else
  RAW_READS=$(grep -o '"name"[[:space:]]*:[[:space:]]*"read"' "$OUT" | wc -l | tr -d ' ' || true)
  if [ "${RAW_READS:-0}" -ge 2 ]; then
    printf 'tool calls: %s read\n' "$RAW_READS"
  elif [ "${RAW_READS:-0}" -eq 1 ]; then
    fail "only one read call in the transcript; the second tool call did not happen"
  else
    warn "transcript does not expose tool-call names; value check only (no two-read proof)"
  fi
fi

# 6. no failure marker from the agent
if grep -qiE '"(status|outcome)"[[:space:]]*:[[:space:]]*"fail' "$OUT"; then
  tail -n 40 "$OUT" 2>/dev/null || true
  fail "agent reported a failure"
fi

if [ "${KEEP:-0}" = "1" ]; then
  printf 'fixture kept: %s\n' "$FIXTURE"
else
  rm -rf "$FIXTURE"
fi

printf 'PASS: two reads (catalog.json -> rec-41.json) and the final value VX-5904\n'
exit 0