# OpenClaw

OpenClaw is an agent that speaks to any OpenAI-compatible endpoint. Put mnemonic-proxy in
front of the engine and the agent gets a verbatim archive of everything it reads and writes, a
`recall` tool it can call itself, masking of large tool outputs, and segmented context with
handoff notes — while the engine only ever sees a window-sized prompt.

This page is the full guide, and the README table points at it.

Tested with **OpenClaw 2026.12.16** (commit `012a457`) and **mnemonic-proxy 0.3.41** on top of a
local `llama-server` (llama.cpp) running `Qwen3.6-35B-A3B-UD-Q4_K_M` on CPU with a
`-c 32768` window. That is the configuration behind every number in this page; other engines,
models and OpenClaw versions may need different keys — the configuration keys below are for
2026.12.16.

## Quick start

1. Start the engine (for example `llama-server` with `-c 32768`) and note its URL.
2. Start the proxy in front of it:

   <!-- readme-test: illustrative -->
   ```sh
   mnemonic-proxy --upstream http://127.0.0.1:8123 --port 8096 --data ./data \
     --config examples/openclaw/config.json
   ```

   `mnemonic-proxy check` against the same engine prints the effective configuration and
   confirms that the engine window and the proxy window agree.
3. Point OpenClaw at the proxy (`http://127.0.0.1:8096/v1`, `api: "openai-completions"`) with
   the configuration in [`examples/openclaw/openclaw.json`](../examples/openclaw/openclaw.json),
   then run the two-tool check in the next section.

The proxy injects the `recall` tool itself: no client-side tool registration is needed.

## Requirements

- OpenClaw **2026.12.16** (other versions: the keys below may differ; the proxy only needs a
  standard Chat Completions endpoint).
- mnemonic-proxy **0.3.41** or newer, with the `[exact]` extra if you want exact token counts
  (optional; the proxy falls back to characters/3.5).
- An OpenAI-compatible engine reachable over HTTP, with a window you are willing to enforce
  (32768 in the tests). llama.cpp/llama-server on CPU is enough; the tested session ran a
  35B-A3B on CPU at about 32 tokens/s of decode.
- Enough RAM for the model plus the proxy. The proxy itself is small; the model is not.
- A client key check is optional (`--client-key-file`); without it the proxy is local-only by
  default (`--host 127.0.0.1`).

## Proxy configuration for a 32K engine

`examples/openclaw/config.json` is a complete proxy configuration for an engine with a 32768
window. It mirrors the values the proxy's automatic configuration produced in the tested
session, so the numbers are not invented:

<!-- readme-test: illustrative ; config: partial -->
```json
{
  "window": 32768,
  "mask_trigger": 20000,
  "mask_target": 10000,
  "keep_recent_tokens": 4000,
  "min_batch_tokens": 4000,
  "tail_max": 6000,
  "reserve": 2048,
  "default_response": 4096,
  "notes_max_tokens": 3072,
  "anchor_min_tokens": 6000,
  "autosave_min_tokens": 4096,
  "pins_max_tokens": 2048,
  "recall_struct_max_tokens": 1024,
  "auto_recall_max_tokens": 1000,
  "mask_tool_args": true,
  "engine_tokenize": true,
  "slot_dir": "./slots",
  "slot_save": true,
  "autosave": true,
  "autosave_idle_s": 60
}
```

What matters, in order:

- `window` is the real window the proxy will enforce. It must be **less than or equal to** the
  engine's context; `mnemonic-proxy check` refuses a configuration where it is larger.
- `mask_trigger` / `mask_target` decide when a tool output becomes a receipt and how much of the
  history stays visible. `20000` / `10000` with a 32K window means masking starts well before
  the window and leaves a usable tail.
- `keep_recent_tokens`, `tail_max` and `reserve` protect the end of the conversation and the
  room for the answer. `min_batch_tokens` avoids masking one tiny output at a time.
- `notes_max_tokens` bounds the handoff note the proxy writes when it cuts a segment.
- `engine_tokenize: true` uses the engine's `/tokenize` for exact counts (with llama.cpp it
  needs `--tokenizer` or the engine's own endpoint); without it the proxy uses characters/3.5.
- `slot_dir` + `slot_save` enable saved engine state (optional). Without them the proxy still
  masks and serves recall from the archive; a restart then re-reads instead of restoring KV.

Run the proxy with `--mode tools` (the default) so it manages the context; `--mode off` is a
plain pass-through and gives you none of this.

## OpenClaw configuration

[`examples/openclaw/openclaw.json`](../examples/openclaw/openclaw.json) is the tested client
configuration (JSON; OpenClaw also accepts JSON5):

<!-- readme-test: illustrative ; config: client -->
```json
{
  "models": {
    "mode": "merge",
    "providers": {
      "local": {
        "baseUrl": "http://127.0.0.1:8096/v1",
        "apiKey": "local",
        "api": "openai-completions",
        "timeoutSeconds": 600,
        "models": [
          {
            "id": "qwen3.6-35b-a3b",
            "name": "Qwen3.6-35B-A3B via mnemonic-proxy",
            "reasoning": true,
            "input": ["text"],
            "contextWindow": 262144,
            "maxTokens": 8192
          }
        ]
      }
    }
  },
  "agents": {
    "defaults": {
      "model": { "primary": "local/qwen3.6-35b-a3b" },
      "compaction": { "enabled": false, "idle": false },
      "contextPruning": { "mode": "off" },
      "timeoutSeconds": 7200
    }
  },
  "tools": {
    "allow": ["read", "write", "edit", "exec"],
    "deny": ["skills_read"],
    "toolSearch": false
  }
}
```

- `baseUrl` points at the proxy, not the engine. `/v1` is included.
- `api: "openai-completions"` is the recommended mode (see [below](#openai-completions-vs-openai-responses)).
- `reasoning: true` enables the model's reasoning output for this model; the proxy forwards it
  and it is not masked.
- `contextWindow` is **not** the engine window. It is OpenClaw's own upper bound for a
  transcript; see [the next section](#contextwindow-must-be-well-above-the-engine-window).
- `maxTokens` is the completion budget for one answer (reasoning included). 8192 was used in
  the tested session; if reasoning is long, raise it or the answer can be cut.
- `compaction.enabled: false` and `compaction.idle: false` disable OpenClaw's automatic and
  idle compaction, so only the proxy manages the window. `/compact` and the overflow recovery
  remain available — and, as explained below, the overflow recovery can still run on its own.
- `contextPruning.mode: "off"` disables OpenClaw's cache-TTL pruning.
- `tools.allow` restricts the agent to reading, writing, editing and executing; `deny` removes
  skills loading; `toolSearch: false` keeps the tool list static (smaller prompts, no tool
  search round trips). Adjust to the agent you run; the tested session used exactly these four.

## contextWindow must be well above the engine window

This is the single most important setting, and the one that is easy to get wrong.

`contextWindow` is what **OpenClaw** believes the model's context is. It is used by OpenClaw's
own pre-request estimator before it sends anything to the proxy. If you set it equal to the
engine window (32768 with a 32768 engine), then as the transcript grows OpenClaw can decide the
next request is too large **locally** and refuse it, or send its own compaction request. Either
way the proxy sees an oversized request and its overflow recovery runs: the history is compacted
and a summary is inserted — even though `compaction.enabled: false`. That summary is OpenClaw's
own text and appears in the archive as a "Compressed history from earlier turns" entry; in the
proxy journal you see the matching `freeze`/`switch` segment change and a refused/clamped
response, not a clean masking-only run.

The tested values:

- engine 32768, OpenClaw `contextWindow: 262144` — clean long sessions, no OpenClaw-side
  compaction, masking and segment cuts handled by the proxy. One session reached 72 minutes and
  a virtual history of 151,346 tokens (prompts up to 26,687 tokens) with 11 segment switches.
- engine 32768, OpenClaw `contextWindow: 131072` — once not enough: a longer session still
  produced a refusal and the recovery, i.e. the compaction summary appeared. That is why the
  example uses 262144.

So: declare **well above** the engine window (262144 in the tests, with a 32768 engine), not
equal to it and not only 4× it. The proxy still enforces the real window: it masks, cuts at a
turn boundary and starts a new segment, and it refuses or clamps if a request would exceed
`window`. The declared value never makes the proxy accept more than the engine can do.

Two related symptoms to recognize:

- `branch` event with `"known": 0` and `segment_miss` ("storia modificata prima del taglio:
  segmenti non applicabili") in the journal: the client resumed with a branch/segment the proxy
  does not have, and the history changed before the last cut, so the old segments are not
  applicable. In a clean append-only session these should not appear. If they do, the client
  resumed from a stale snapshot or the transcript was edited — check the client side before
  blaming the proxy.
- `response_clamped` / a final answer that stops mid-sentence: the completion budget
  (`maxTokens` or the proxy's `default_response`) was too small for reasoning + answer.

## reasoning: true

Set `reasoning: true` for the model. The proxy forwards reasoning content to and from the engine
and keeps it out of the masked text; it is part of what `recall` can return. With reasoning off
the agent still works, but the tested configuration had it on, and long reasoning is what makes
the `maxTokens` budget above relevant. If you see answers that stop after a long reasoning
trace, raise `maxTokens` (or the model's reasoning budget) before changing anything else.

## openai-completions vs openai-responses

Use `openai-completions` (Chat Completions) — it is the mode the long session, the two-tool
check and the integration test use, and the one the rest of the documentation targets.

`openai-responses` was tested only with a trivial "pong" against the same proxy:
`openclaw agent --session-key resp-test --message "Reply with exactly: pong"` returned `pong`
with exit code 0 and an HTTP 200 from the proxy. That proves the responses endpoint is reachable
and the proxy passes it through; it is **not** evidence for long sessions, tool loops or recall
over time, and this guide does not document it for production use. If you try it, start with a
pong and then a two-tool check; if the second tool call does not happen or the final value is
wrong, go back to `openai-completions`.

## How to verify that the configuration works

Do the two-tool check first (it needs no long session), then a long session if you need one.

### 1. The two-tool check (documentation smoke)

The documented test is: read `catalog.json` to find the record file, read that file, return its
exact value. With `catalog.json` = `{"amber": "rec-41.json"}` and `rec-41.json` =
`{"value": "VX-5904"}`, the expected final value is `VX-5904`, produced by **two** `read` calls
and no failures. `examples/openclaw/smoke.sh` runs exactly that against a running proxy and
engine and prints PASS/FAIL; the CI test (`tests/test_openclaw_integration.py`) replays the same
request shape against a fake engine, so it runs in CI without OpenClaw or a model.

Manual form (the paths are absolute so the tool does not resolve them under the workspace root):

<!-- readme-test: illustrative -->
```sh
openclaw --profile pilot agent exec --config ./openclaw.json \
  --cwd /absolute/path/to/fixture \
  --model "local/qwen3.6-35b-a3b" --code-mode direct --json \
  "Read catalog.json to find amber's record file. Read that file and return only its exact value."
```

A run with a relative `--cwd` produced extra path failures in the tested session; the absolute
path is the clean form. Check the JSON output for two `read` tool calls and the final value.

### 2. The proxy journal

The journal is one JSON object per line in `data/journal.jsonl`. Event names and the fields that
matter in the tested session:

| Event | What it tells you | Clean run looks like |
|---|---|---|
| `request` | one inference; `prompt`/`completion` token counts, segment | one per model turn, prompt grows with history |
| `recall` | the model called `recall`; `args` (query/path/id), `results` (ids, indexes, ranks, tokens), `chars`, `tokens`, `ms` | present whenever the model needs something older; `results` non-empty |
| `recall_use` | a recall result was used in the next round | follows the `recall` events that mattered |
| `mask` | tool outputs replaced by receipts; `ids`, `tokens_masked`, `tokens_saved`, `pieces` | appears when outputs exceed `mask_trigger` |
| `mask_measured` / `mask_cost` | measurement/accounting around a masking | alongside `mask` |
| `freeze` | the history was cut at a turn boundary; `seg`, `cut_index`, `cut_kind` | appears when the window is crossed, at a clean turn boundary |
| `notes` | handoff note written for the new segment; `seg`, `handoff_status` | `handoff_status: "clean"` |
| `switch` | new segment started; `seg`, `cut_index`, `notes_msg_tokens` | `seg` increases by one; conversation continues |
| `branch` | the client sent a branch/segment the proxy tracks; `known` | in a clean run `known` is 1, or the event is absent |
| `segment_miss` | the history changed before the last cut, so the segments are not applicable | **should not appear** in a clean run |
| `window_guard` | a request would exceed the window; `violations` | `0` |
| `response_clamped` | the answer was clamped/shortened | should not appear for normal answers |

Quick counts:

<!-- readme-test: illustrative -->
```sh
grep -c '"event": "switch"' data/journal.jsonl
grep -c '"event": "segment_miss"' data/journal.jsonl
grep -c '"event": "recall"' data/journal.jsonl
```

A healthy long run with the proxy in charge has `switch`/`freeze` when the window is crossed
(that is the proxy segmenting, not OpenClaw compacting), `recall` events with hits when the
model asks for old text, and **no** `segment_miss`. If `segment_miss` or a "Compressed history
from earlier turns" entry appears, OpenClaw's own recovery ran: a request was refused as too
large, which points back at `contextWindow` (or at a request the proxy refused for a different
reason — check the `window_guard`/clamp events and the engine's response).

### 3. The archive

The archive is `data/archive.sqlite` (the `--data` folder). It keeps the verbatim outputs that
were masked, keyed by ids like `r8b6eed0a3207` that appear in receipts and in the journal.
Search it read-only with the MCP server, which also serves the journal:

<!-- readme-test: illustrative -->
```sh
mnemonic-mcp --db ./data/archive.sqlite --journal ./data/journal.jsonl
```

Then call its `recall` tool with the conversation id and a query (for example the exact string
you expect to have been masked), or its `conversations`/`journal` tools to list what is there.
A recall that returns the old text proves the archive survived the cut; a recall that returns
only a receipt means the text was never archived (check `mask` and the archive size).

To see the compacted summary when OpenClaw's recovery ran, search the archive for
`Compressed history from earlier turns`; its presence means the recovery happened, not that the
proxy is broken.

### 4. End-to-end expectations

For the tested setup (OpenClaw 2026.12.16, proxy 0.3.41, 32768 engine, `contextWindow:
262144`):

- two-tool check: final value `VX-5904`, two `read` calls, zero failures, ~18 s;
- long session: requests grow, masking kicks in, `switch` events increase the segment, `recall`
  returns older text, no `segment_miss`, no OpenClaw-side compaction (no "Compressed history
  from earlier turns" in the archive), final answers complete.

## Limits

Only what was tested, nothing more.

**Tested**

- OpenClaw 2026.12.16, `openai-completions`, mnemonic-proxy 0.3.41, llama.cpp on CPU with
  Qwen3.6-35B-A3B Q4_K_M (UD), engine window 32768, proxy window 32768.
- Sessions up to 72 minutes with virtual history up to 151K tokens (prompts up to 26,687
  tokens), 167 proxy requests, 11 segment switches, 30 `recall` events (15 requests + 15 uses),
  masking active, `read`/`write`/`edit`/`exec` tools.
- The two-tool check (`catalog.json` → `rec-41.json` → `VX-5904`) with two `read` calls and no
  failures.
- `openai-responses` with a single "pong" message (HTTP 200, `pong`, exit 0) — only that.

**Not tested**

- Other engines and models (Strata, ds4, other quantizations, GPU engines, different context
  sizes).
- Web, email, messaging channels, scheduled tasks.
- OpenClaw persistent memory (its own memory features) together with the proxy.
- Subagents.
- `openai-responses` in long sessions or with tool loops.
- Anything about OpenClaw versions other than 2026.12.16.

These are not known to fail; they were simply not exercised. Do not claim them in a demo or a
submission.

## Troubleshooting quick hits

- **OpenClaw refuses a request as too large / the archive grows a "Compressed history..." entry:**
  `contextWindow` is not well above the engine window. Raise it (262144 with a 32768 engine) and
  confirm with a fresh session; the proxy journal should then show only `mask`/`switch`, no
  `segment_miss`.
- **The agent never calls `recall`:** nothing is wrong by default; the model may not need it.
  Check that the proxy injected it (`tools` of the first engine request include `recall`) and
  that the client tools do not need it.
- **Answers stop early:** raise `maxTokens` / the model's reasoning budget; check
  `response_clamped` and the proxy's `default_response`.
- **Tool output is missing from what the model sees:** that is masking; the text is in the
  archive and reachable with `recall` by id. If the model needs it repeatedly, raise
  `mask_trigger` or lower `mask_target` for that session.
- **`segment_miss`:** the client resumed with a stale branch/segment or edited the transcript
  before the last cut. Resume from the current segment or start a fresh session; do not force
  the old segments.

## Files in this repository

- [`examples/openclaw/openclaw.json`](../examples/openclaw/openclaw.json) — OpenClaw client
  configuration (proxy as provider, `reasoning`, `contextWindow` above the engine window,
  compaction and pruning off).
- [`examples/openclaw/config.json`](../examples/openclaw/config.json) — proxy configuration for a
  32K engine.
- [`examples/openclaw/smoke.sh`](../examples/openclaw/smoke.sh) — manual two-tool smoke against a
  real proxy and engine, printing PASS/FAIL.
- [`tests/test_openclaw_integration.py`](../tests/test_openclaw_integration.py) — CI test with the
  real OpenClaw request shape against the fake engine (no OpenClaw, no model).

The README table links here.