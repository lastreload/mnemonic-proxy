# OpenClaw example

Minimal, tested setup for OpenClaw 2026.12.16 in front of a local engine, with
mnemonic-proxy managing context (archive, `recall`, masking, segments).

Files:

- `openclaw.json` — OpenClaw client configuration: a custom provider pointing at the proxy,
  `api: "openai-completions"`, `reasoning: true`, `contextWindow: 262144` (well above the
  engine's 32768), compaction and cache-TTL pruning off, `read`/`write`/`edit`/`exec` allowed.
- `config.json` — mnemonic-proxy configuration for an engine with a 32768 window.

## Steps

1. Start the engine, e.g. llama.cpp with a 32K window:

   ```sh
   llama-server -m <model>.gguf -c 32768 --port 8123
   ```

2. Start the proxy in front of it (the proxy's `--data` folder holds the archive and the
   journal):

   ```sh
   mnemonic-proxy --upstream http://127.0.0.1:8123 --port 8096 --data ./data \
     --config config.json
   ```

   Check it with `mnemonic-proxy check --upstream http://127.0.0.1:8123 --port 8096
   --data ./data --config config.json`; it must be ready and report the 32768 window.

3. Point OpenClaw at the proxy. Either copy `openclaw.json` to the profile's config, or pass it
   with `--config` when you run the agent. The provider base URL must be
   `http://127.0.0.1:8096/v1` (or the proxy's address) and the model id must match the engine's
   `/v1/models` id.

4. Run the two-tool check. From this directory:

   ```sh
   ./smoke.sh
   ```

   `smoke.sh` creates a fresh fixture with `catalog.json` (`{"amber": "rec-41.json"}`) and
   `rec-41.json` (`{"value": "VX-5904"}`), runs OpenClaw with the documented prompt, and checks
   that the final answer is `VX-5904` with two `read` calls and no failures. Override the
   defaults with environment variables: `PROXY`, `OPENCLAW`, `PROFILE`, `CONFIG`, `MODEL`,
   `TIMEOUT`, `KEEP=1` to keep the fixture.

   Expected tail: `PASS: two reads (catalog.json -> rec-41.json) and the final value VX-5904`.

5. For a long session, use the same provider but let the transcript grow past 32K: the proxy
   masks large tool outputs, cuts at a turn boundary and starts a new segment; the agent can
   `recall` the masked text. Verify in `./data/journal.jsonl` (`switch`, `freeze`, `recall`,
   `mask`, and no `segment_miss`) and in `./data/archive.sqlite` with
   `mnemonic-mcp --db ./data/archive.sqlite`.

## Why `contextWindow` is 262144

It is OpenClaw's own upper bound for a transcript, not the engine's window. With a 32768 engine,
declaring 32768 makes OpenClaw refuse long transcripts locally and run its own overflow recovery
(which compacts even with `compaction.enabled: false`). Declaring 262144 keeps OpenClaw from
refusing; the proxy still enforces 32768 by masking and segmenting. See the full guide in
`../../docs/openclaw.md`, section "contextWindow must be well above the engine window".

## Limits

Only the tested combination is covered: OpenClaw 2026.12.16, `openai-completions`,
mnemonic-proxy 0.3.41, llama.cpp on CPU with Qwen3.6-35B-A3B Q4_K_M, engine window 32768.
Other engines/models, web/email/channels, scheduled tasks, OpenClaw persistent memory,
subagents and `openai-responses` in long sessions are not tested (a pong-only check was done
for `openai-responses`). See `../../docs/openclaw.md` for the full list.