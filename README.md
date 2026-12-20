<p align="center">
  <img src="https://raw.githubusercontent.com/lastreload/mnemonic-proxy/main/docs/assets/hero.jpg" alt="Mnemonic Proxy" width="100%">
</p>

<h1 align="center">Mnemonic Proxy</h1>

<p align="center"><em>Like Johnny, your agent carries more than its head can hold — and keeps working for hours.</em></p>

<p align="center">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue.svg"></a>
  <img alt="Python ≥ 3.10" src="https://img.shields.io/badge/python-%E2%89%A53.10-blue.svg">
  <a href="https://lastreload.github.io/mnemonic-proxy/"><img alt="Project page" src="https://img.shields.io/badge/page-lastreload.github.io-ff2bd6.svg"></a>
</p>

Mnemonic Proxy lets a coding agent work for hours with a local model, even when the model's context window is small.

Without it, a long session ends in auto-compaction: the agent keeps working from a summary of a summary, slowly
forgets the details, and redoes work or research it had already done.

Mnemonic Proxy works differently. It sits between your agent and your model server. Old tool outputs leave the
prompt, so the window does not fill up. They are not summarized and not thrown away: every message stays on disk,
word for word, and the model can read it back with a `recall` tool when it needs it.

It is for you if you run a local model server (Strata, llama-server, Ollama, LM Studio, Unsloth, ds4-server,
[Halogen](docs/engines.md#halogen-via-generic-openai), [Colibri](docs/engines.md#colibri-via-generic-openai) or
any OpenAI-compatible server) and a coding agent (Claude Code, Codex, opencode, pi, omp, Hermes, DeepSeek Harness, Continue), and you are tired
of auto-compaction.

> [!TIP]
> **What you don't need**
> - **No database server, no vector store, no embedding model.** The archive is a SQLite file in a local data folder.
> - **No dependencies.** Python 3.10+ and its standard library. The optional `[exact]` extra adds `tokenizers` and
>   `jinja2` for exact token counts.
> - **No Docker, no GPU, no cloud account, no API key** for the proxy itself. It talks only to the model server you
>   point it at.
> - **No patches and no retraining.** Point your agent at the proxy and turn off its own auto-compaction; give your
>   engine a window of at least 16K.
> - **No model to try it:** `uvx mnemonic-proxy demo` (or `pip install mnemonic-proxy`, then `mnemonic-proxy demo`)
>   shows archive, masking and recall in about a second, without a model or a GPU.

<p align="center">
  <img src="https://raw.githubusercontent.com/lastreload/mnemonic-proxy/main/docs/assets/replay.gif" alt="Replay: a question answered from three hours earlier with one recall call" width="100%">
</p>

<p align="center"><sub>A real session, three hours in: one recall call brings back the first version of a code block,
exactly as it was written.</sub></p>

## What it does for you

Measured on our hardware, mostly single runs ([details](docs/benchmarks.md)):

- **Hours on one GPU.** A 3 h 15 min coding session on a single 12 GB GPU: 448K tokens of history, at most 105K in the
  prompt at any time (128K window).
- **Better answers than a summary.** On 100 AgentLongBench questions about old tool outputs, the same model answered
  86 right with the proxy in a 32K window, 47 with a model-written summary and 69 with the full history in a larger
  window. A repeat run gave 85, 57 and 75. The proxy runs used the recommended recall options
  (`recall_struct`, `recall_flex`, `recall_multi`), which are off by default; without them the 128K half drops
  sharply ([details](docs/benchmarks.md#benchmark-agentlongbench-with-a-32k-window); how to turn them on in the
  [Quick start](#quick-start)).
- **Fast resume.** A 110K-token conversation comes back from disk in 1.4 s instead of about 50 s, on engines that
  can save their state (measured on a Strata development build; not re-measured on the release).
- **Read-only search from a new session.** `mnemonic-mcp` serves the same archive over MCP (`recall`,
  `conversations`, `journal`); a new session can look back at past conversations without starting the proxy, and
  it never writes.

## What it does not do

- It does not make the model smarter. Keeping the text exact does not guarantee that the model looks for it, or
  looks in the right place.
- Search is by words, not by meaning: a paraphrase with no word in common can miss.
- A block stored once because two conversations share it byte-for-byte is reachable by id in either
  conversation, but a search in the second one does not return it: searches are scoped to the conversation
  before they look.
- Fast resume needs a server that can save its state: llama-server and Strata (ds4-server keeps its own, and
  Colibri resumes on its own with `Q38_PREFIX_DISK=1`). The other servers get everything else.
- The model still sees one window at a time. The rest is retrievable, not "in context".
- The read-only MCP server has no request in flight, so it has no chain: it searches the whole conversation you
  name and refuses to guess which conversation that is when the archive holds several. It cannot reproduce the
  proxy's per-request branch isolation.
- `forget` removes the archive copy, not the client's own context: a session that keeps running with the same
  conversation id re-archives it on the next request, so close/reset the session first.
- In OFF mode the id is canonical: a block stored with a trailing-whitespace suffix can be returned by another
  conversation's id lookup (same canonical id, raw suffix from the first owner). Only relevant if data is
  encoded in that suffix.
- The read-only MCP id lookup with an explicit conversation still requires that conversation to own the row in
  twin mode: a shared block stored under another conversation is refused to an explicit caller that has twin
  membership. That is an overblock, not a disclosure.
- Our numbers come from single runs on our machines. [What we have not proven](docs/limits.md) lists the gaps.

## Quick start

You need:

- Python 3.10 or newer;
- a model server that is already running, with a context window of at least 16K tokens (32K or more is better);
- a model that can call tools, so it can use `recall`.

The proxy does not run a model itself. It talks to your server.

<!-- readme-test: ci -->
```sh
pip install mnemonic-proxy
mnemonic-proxy check --upstream http://127.0.0.1:8095 --port 8096 --data ./data
mnemonic-proxy --upstream http://127.0.0.1:8095 --port 8096 --data ./data
```

`--upstream` is the address of your model server. `check` tells you `READY`, or what to change, line by line.

Then point your agent at the proxy, `http://127.0.0.1:8096/v1`, instead of the server, and turn off the agent's own
auto-compaction (next section).

The benchmark numbers above used options that change what the model sees, so they are off by default. To use them,
put them in a `config.json`, pass `--config config.json` to both commands, and start a new conversation:

<!-- readme-test: illustrative; config: proxy -->
```json
{
  "recall_struct": true, "recall_flex": true, "recall_multi": true,
  "mask_reasoning": true, "mask_tool_args": true, "tools_paging": true
}
```

The full recommended configuration, saved state included, is in [Configuration](docs/configuration.md).

To upgrade, run `pip install --upgrade mnemonic-proxy` in the same environment and restart the proxy.

## Connect your agent

Two changes in every agent: the address, and its own auto-compaction off, so two context managers do not fight over
the same history.

| agent | point it at | turn off | setup |
|---|---|---|---|
| Claude Code | `ANTHROPIC_BASE_URL=http://127.0.0.1:8096` (no `/v1`) | `DISABLE_AUTO_COMPACT=1` | [Claude Code](docs/agents.md#claude-code-anthropic-messages) |
| Codex | `base_url = "http://127.0.0.1:8096/v1"`, `wire_api = "responses"` | `model_auto_compact_token_limit = 100000000` | [Codex](docs/agents.md#codex-openai-responses) |
| opencode | `http://127.0.0.1:8096/v1` (`openai-compatible` provider) | `"compaction": {"auto": false}` | [opencode](docs/agents.md#opencode-chat-completions) |
| pi, omp | `http://127.0.0.1:8096/v1` (`openai-completions`) | `"compaction": {"enabled": false}` | [pi](docs/agents.md#pi-hermes-continue--chat-completions) |
| Hermes Agent | `http://127.0.0.1:8096/v1` (custom provider) | `compression.enabled: false` | [Hermes](docs/hermes-agent.md) |
| OpenClaw | `http://127.0.0.1:8096/v1` (custom provider, `openai-completions`) | `agents.defaults.compaction.enabled: false` + `agents.defaults.contextPruning.mode: "off"` | [OpenClaw](docs/agents.md#openclaw-openai-compatibles) |
| DeepSeek Harness (`dsh`) | `baseURL: http://127.0.0.1:8096/v1` (`openai-completions`) | `compaction-basic`, `tool-result-pruner`: `disabled: true` | [DeepSeek Harness](docs/agents.md#deepseek-harness-chat-completions) |
| Continue, other Chat Completions clients | `http://127.0.0.1:8096/v1` | the client's own context compaction | [Chat Completions](docs/agents.md#pi-hermes-continue--chat-completions) |

Ollama and LM Studio: give the model a context of 32768 first. With their default (4096 or 8192) they silently drop
part of long prompts. [Engines](docs/engines.md) has the command for each server.

## How it works

1. **Hide.** When the prompt grows, old tool outputs (and, with `mask_reasoning`, old reasoning) are replaced by a
   one-line receipt with an id.
   The receipt says what the call was and how it ended.
2. **Keep.** The original text goes to a local SQLite archive, unchanged.
3. **Recall.** The model gets a `recall` tool to search the archive and read any piece back. The proxy answers these
   calls itself; your agent never sees them.
4. **Start a new segment.** If the window still fills up, the model writes handoff notes and continues in a fresh
   segment. The old messages stay in the archive and remain searchable.
5. **Resume fast.** On servers that support it, the engine state is saved to disk, so a long session restarts in
   seconds instead of being read again.

## Privacy

Everything stays on your machine. The proxy talks only to the server you give it, with no telemetry. The archive is
plain text and holds everything the agent saw, secrets included: protect the `data` folder. The proxy listens on
`127.0.0.1` without client authentication by default. Client authentication is optional: `--client-key-file` enables it; `--api-key-file` instead supplies the engine's
key. A public bind without a client key warns but still starts. These flags do not provide HTTPS or make the
service Internet-ready: keep it local or separately protect the network/transport. [Security](docs/security.md)

## Documentation

- [Install and platforms](docs/install.md): Linux, macOS, Windows, WSL, a one-click launcher
- [Agents](docs/agents.md): full setup for each agent, tested versions
- [Engines](docs/engines.md): Strata, llama-server, ds4-server, Ollama, LM Studio, Unsloth, Halogen and Colibri (generic OpenAI), saved state
- [Configuration](docs/configuration.md): every option, and what the automatic configuration picks
- [How it works](docs/how-it-works.md): the long version, step by step
- [Twin protocol v1](docs/twin-protocol.md): the compact marker dialect for models trained to work with the proxy (opt-in)
- [Benchmarks](docs/benchmarks.md): the long session, AgentLongBench, recall, saved state
- [What we have not proven](docs/limits.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Security](docs/security.md): exposure, keys, what the archive holds
- [Forgetting a conversation](docs/manual-forget.md): removing a conversation from the archive
- [Shutdown contract](docs/shutdown.md): first Ctrl+C, active requests and SQLite safety
- [Tools](docs/tools.md): archive audit, restore measurement, dashboard, the proxy's own endpoints
- [Development](docs/development.md): tests, and how this documentation is tested
- [Credits and license](docs/credits.md): thanks, citation

## Credits and license

Developed and benchmarked mainly with [Strata](https://github.com/Niko1221/Strata), by Niko1221 and contributors.
Mnemonic Proxy is maintained independently and also supports the other servers listed above.

MIT license. Author: Maurizio Verde — LastReload.
