# Twin protocol v1

A **twin model** is trained or fine-tuned to read the proxy's compact marker dialect and emit structured
instructions back. The protocol replaces prose placeholders with archive references, adds a cited facts
register and a window budget, and accepts explicit pin, fact, drop and failure marks.

This page is the **normative specification** of `v1`: marker syntax, ownership, escaping, persistence, limits
and compatibility requirements. Examples illustrate ordinary use; their ids and counts are illustrative,
not execution evidence. Everything here is **opt-in**. The default is off; see [Protocol off](#protocol-off)
and [Verification and proof limits](#verification-and-proof-limits).

- [Turning it on](#turning-it-on)
- [Direction and shape](#direction-and-shape)
- [Field grammar](#field-grammar)
- [Proxy to model](#proxy-to-model)
- [Model to proxy](#model-to-proxy)
- [Escaping and security](#escaping-and-security)
- [Conversation scope and persistence](#conversation-scope-and-persistence)
- [Prefix cache and counting](#prefix-cache-and-counting)
- [A complete turn](#a-complete-turn)
- [Protocol off](#protocol-off)
- [Options](#options)
- [Verification and proof limits](#verification-and-proof-limits)
- [What v1 does not do](#what-v1-does-not-do)

## Turning it on

The choice is **per conversation**, with two possible handshake sources:

| source | setting |
|---|---|
| configuration | `twin_protocol: "v1"`, globally or in a [model profile](configuration.md#model-profiles) |
| request header | `X-Mnemonic-Twin: v1`, only when `twin_accept_header` is true and configuration is empty |

A **nonempty configuration wins**, including an invalid configuration. An unsupported configured version
keeps the protocol off; a valid header cannot override it. The empty configuration is the default and permits
an accepted header to select `v1`. With neither selection, the protocol is off. Version selection trims
surrounding whitespace and is case-insensitive; unsupported nonempty values are not guessed or upgraded.

The first request records `v1` or off in the archive:

- A recorded choice remains in force when configuration or headers subsequently change.
- An existing conversation without a recorded choice predates the protocol and stays off. An attempted
  activation is reported as `twin_legacy_conversation`; the existing prefix must not change.
- An unsupported selected version produces a `twin_unknown_version` journal event identifying its source.
  An unknown **stored** version also means off and is journalled once for that stored value and conversation,
  not on every history rescan. It does not fall back to configuration or a header.

## Direction and shape

Each individual marker occupies **one line**, between `<|` and `|>`. Index and facts blocks contain multiple
lines bounded by single-line fence markers.

| direction | markers |
|---|---|
| proxy → model | `<\|mnemo v1\|>` `<\|mem …\|>` `<\|index\|>…<\|/index\|>` `<\|facts\|>…<\|/facts\|>` `<\|budget …\|>` |
| model → proxy | `<\|pin …\|>` `<\|fact …\|>` `<\|drop …\|>` `<\|failed …\|>` |

Only the proxy writes live proxy → model markers. Emitting them in an answer does not update proxy state.
The model may emit model → proxy marks in its assistant **answer text**. Reasoning and tool arguments do not
supply instructions to the mark reader.

`<|mnemo v1|>` appears exactly once in each physical prompt: after the leading system message, or first when
there is no leading system message. It is constant and contains no changing state.

## Field grammar

```text
marker      = "<|" kind { " " field } "|>"
kind        = "mem" | "index" | "/index" | "facts" | "/facts" | "budget"
            | "pin" | "fact" | "drop" | "failed"
field       = name "=" value
name        = ( "a".."z" | "_" )+
value       = bare | quoted
bare        = { any character except whitespace, '"' and "|" }+
quoted      = '"' { escaped } '"'
escaped     = any character except '"', "\", "|" and line/control whitespace
            | "\\" | '\"' | "\x7c"
handshake   = "<|mnemo v1|>"
```

Rules for writers and readers:

1. **One line.** Production collapses runs of whitespace in values to a space. Quoted values cannot contain
   literal tabs or line breaks. Multiline or malformed mark syntax is not an instruction.
2. **Quote when needed.** A nonempty value is bare when it contains no whitespace, `"` or `|`; otherwise it
   is double-quoted. Within quotes, `\` becomes `\\`, `"` becomes `\"`, and every `|` becomes `\x7c`.
   Field text therefore cannot close its own marker or open another live one.
3. **Fixed production order.** Proxy-written fields follow the order documented below. Readers accept any
   field order. Repeated field names are read with the last value taking precedence.
4. **Empty fields are omitted.** Writers do not produce `key=`. An absent optional field means not known.
5. **Unknown fields are ignored**, subject to the marker-size limit. Compatible additions do not change the
   meaning of an existing field.
6. **Recognition is case-insensitive** for marker kinds and field names, and accepts horizontal whitespace
   after `<|` and between fields. Production is lowercase, with no whitespace after the opening. The kind
   must be complete, not a prefix of another word. The handshake is the explicit exception to `name=value`.

### Processing limits

The following are fixed v1 mark-processing limits, not configurable token budgets:

| limit | maximum |
|---|---|
| marks considered in one assistant message | 64 |
| marks considered across one request, including history scans and internal responses | 512 |
| complete marker text, including delimiters | 8192 characters |
| decoded `key`, `id` or `src` field | 128 characters each |
| decoded `value` or literal `text` field | 2048 characters each |

Marks are considered in their original order. Limits bound scanning and side effects together: already-seen
or refused marks also consume the applicable scan allowance. Once an allowance is exhausted, later marks are
not applied. A marker or field above its size ceiling is **rejected**, not truncated into a different valid
instruction. These application limits do not authorize a client-output filter to truncate ordinary text.

Facts rendering loads at most **128 active facts**, newest updates first, together with the total active
count. Additional active facts remain stored and contribute to the omission count.

## Proxy to model

### `<|mnemo v1|>` — dialect version

Constant, once per physical prompt. No fields.

### `<|mem …|>` — a hidden block

A placeholder replaces a block removed from the physical prompt. The archive retains the original text.
`recall id=<id>` retrieves it, subject to recall paging and context limits; quoted content in the physical
recall result receives the encoding described under [Escaping and security](#escaping-and-security).

| field | required | meaning |
|---|---|---|
| `id` | yes | archive id accepted by recall, for example `r1a2b3c4d5e6` |
| `kind` | yes | `tool` result, `msg` user/assistant message, `think` reasoning, or `args` tool-call arguments |
| `tok` | yes | proxy token count for the hidden block, not a guarantee of engine billing |
| `prov` | yes | provenance, as defined below |
| `key` | no | persisted rare terms, comma-separated; zero to five terms |
| `src` | no | readable origin, such as `read svc/01.yaml` |

```text
<|mem id=r1a2b3c4d5e6 kind=tool tok=3200 prov=tool_verified key=payments,replica,wal src="read svc/01.yaml"|>
```

`superseded` is **not written into inline placeholders**. It belongs only to the dynamic tail index, so a
later observation cannot retroactively rewrite a frozen placeholder.

**Provenance is deterministic**, based on role, text and accepted failure marks:

| value | meaning |
|---|---|
| `tool_verified` | an archived tool result with no recognized failure and no accepted `failed` override |
| `tool_error` | a tool result with a recognized failure anywhere in its full output, or an accepted `failed` mark |
| `user` | user-authored text |
| `assistant` | assistant answer, reasoning or tool arguments |
| `note` | proxy-generated notes |
| `pin` | a pinned point |

The failure scan examines the **full tool output**, not just a prefix. Recognized failures include error
labels, tracebacks, missing-file errors and nonzero exit indications. This full-output classification is a
twin-only rule: the legacy off-mode receipt heuristic is unchanged.

An accepted `failed` mark takes precedence over text classification everywhere: inline placeholders, tail
index and recall metadata all report `tool_error` when subsequently rendered. A later `drop` cannot downgrade
it. This explicit provenance update is distinct from supersession: supersession never changes inline text.

`tool_verified` means the archive holds what the tool returned, unmodified. It is **not** an endorsement of
truth, freshness or semantic success. The physical rendering may quote protocol-like text without changing
that raw archive record.

### `<|index|>` … `<|/index|>` — hidden-block index

One line per hidden block, newest first. Fields have the same meaning and order as a placeholder, without
`src` or the per-line marker wrapper; optional `superseded` appears between `prov` and `key`:

```text
<|index|>
id=r4b814a23482d kind=tool tok=663 prov=tool_verified key=payments,replica,wal
id=r89435d891b94 kind=tool tok=663 prov=tool_verified superseded=r4b814a23482d key=payments,replica
+7 older (recall query)
<|/index|>
```

**Supersession is an identity link**, computed only for this dynamic tail index:

- Same file: equal normalized path arguments; `src/./a.py` and `src/a.py` match, with backslashes treated as
  path separators.
- Same command: the same tool and command string after collapsing whitespace. Different command options
  identify a different command.
- Each block links to its **immediate successful successor**, not directly to every later observation.
  Following successive links reaches the latest successful observation.
- Failed operations, including explicit `failed` overrides, cannot supersede earlier observations. A failed
  rerun between two successful observations is skipped. Unknown resource identities remain unlinked.

No content-similarity heuristic is used. Appending a successful reread changes the tail index, never a frozen
inline `<|mem …|>`.

**Hard token ceiling.** `twin_index_max_tokens` covers the entire emitted index: opening and closing fences,
all included lines, separators and any `+N older (recall query)` line. Newest lines have priority; omitted
lines are counted, not deleted. If the required framing or omission notice cannot fit, the block is omitted
rather than exceeding its cap. A cap of **0 disables the block**, including its omission line. Omission
counts remain exposed in budget metadata even when no index can be emitted. With no hidden blocks, there
is no index. Hidden text remains reachable through recall.

### `<|facts|>` … `<|/facts|>` — facts register

Active facts are rendered one per line, sorted by key, each with a mandatory archive citation:

```text
<|facts|>
key=port value=47213 src=r1a2b3c4d5e6
key=replica value=db-pay-02 src=r89435d891b94
<|/facts|>
```

Selection prioritizes the newest updates among at most 128 loaded active facts. The total active count
includes facts outside that load bound. `twin_facts_max_tokens` is a **hard ceiling on the whole block**,
including fences and any omission line, with the same framing rule as the index. Omitted active facts are
counted; no fact is deleted merely because it does not fit. Cap **0 disables the entire facts block**;
omission counts are still available in budget metadata outside that zero cap.

### `<|budget …|>` — current window state

```text
<|budget used=70% hidden=14 archived=48k|>
```

| field | meaning |
|---|---|
| `used` | current physical-prompt occupancy, quantized down to `twin_budget_bucket` percentage points |
| `hidden` | full number of hidden blocks before index truncation |
| `archived` | their token total, rounded down to thousands (`48k`); below 1000, the plain number |

Budget metadata also exposes index and facts omission counts independently of whether either capped block
is emitted. A missing block must not be interpreted as evidence that nothing was omitted.

The state is regenerated **last on every physical engine call**, including each internal recall round.
`used` counts that round's prompt and tools **without the state message itself**, using the stable count
specified below. It never reuses a previous round's occupancy or includes an old state message. There is one
current state message, not one appended copy per round.

## Model to proxy

Marks are accepted only from original assistant **answer text** in the current conversation. They are
validated and applied before that text is neutralized for the physical prompt. User messages, tool results,
system/developer content, reasoning and tool-call arguments are not instruction sources.

### `<|pin id=…|>` / `<|pin text="…"|>` — preserve a point

`id` pins a readable head of the referenced archived block. `text` pins literal text, within the field-size
limit. Pins reuse the existing pinned-points storage, `Pinned points` prompt block, `pins_max_tokens` ceiling
and `/v1/strata/marks` API. A pinned quote is content, never a live instruction.

```text
<|pin text="The payments service uses the replica documented in its configuration."|>
```

### `<|fact key=… value=… src=…|>` — record a cited current value

```text
<|fact key=port value=47213 src=r1a2b3c4d5e6|>
```

`key`, `value` and `src` are all required. `src` must resolve to an archive block belonging to the current
conversation. Missing or unusable citations are refused and journalled as `twin_fact_refused`; the proxy
never invents a source. The citation establishes provenance, not that the source logically proves the claim.

A new fact with an existing key replaces its active value. Previous values remain stored, inactive and
auditable. Rescanning the same accepted fact does not reactivate an obsolete value or repeat its effect.

### `<|drop id=…|>` / `<|failed id=…|>` — hide a tool result

Both marks hide a tool result of the **current history**, retaining its raw archive content for recall.
`failed` also fixes its effective provenance to `tool_error` and excludes it as a superseding observation.

These are **conversation-scoped twin marks**, not writes into the ordinary global mask table. An accepted
mark cannot hide an identical block in another conversation, including an off-mode conversation. Repeated
marks have no duplicate effect; `failed` dominates `drop` regardless of insertion order. Invalid targets
are refused and refusals are deduplicated across identical rescans.

No mark deletes archive content or grants access to another conversation's data.

### Responses, internal rounds and client visibility

Marks are applied from both the final answer and **every intermediate internal response**, before that
response can be discarded or rewritten. Each original mark has its effect once; later history rescans do
not repeat accepted effects or duplicate their journal events.

By default, marks remain visible in the client's answer. `twin_strip_marks: true` removes syntactically valid
model → proxy marks from the client copy without changing validation or applying newly assembled text as an
instruction. Stripping works across streaming chunk boundaries and preserves the order of answer text,
reasoning and tool-call deltas. Only original contiguous marks are candidates: removal must not create a new
live marker from surrounding fragments. Incomplete or malformed text is not silently truncated to satisfy a
filter buffer size. A stripped mark is not evidence that it passed citation, target or processing limits.

## Escaping and security

### One reversible layer at the physical boundary

The archive and persisted raw messages remain **unchanged**. When the protocol is on, the physical rendering
encodes original non-proxy text **once**, immediately before it is sent to the engine. Encoding recognizes
protocol openings in either direction, including their closing-fence forms, case variants and optional
horizontal whitespace. Unrelated chat-template tokens remain untouched.

For a recognized opening, add **one backslash before its opening pipe**, after any existing backslashes:

- zero existing backslashes becomes one;
- one existing backslash becomes two;
- in general, a run of `n` backslashes becomes `n + 1`.

This is **reversible and deliberately not idempotent**. `restore()` removes exactly one such encoding layer:
`restore(neutralize(raw)) == raw`, including originally preescaped text. Applying the encoder twice adds two
layers; callers must not repeatedly encode already-rendered prompts. Restoration is for text known to be
encoded, never a preprocessing step for untrusted raw input.

### Coverage

All historical message roles, **including assistant history**, are neutralized in their physical copies.
This covers answer text, reasoning fields, tool-call argument strings and consecutive text content parts.
Original assistant answer text is scanned first for model → proxy instructions; both directions are then
inert in its history rendering. Assistant-authored proxy → model markers are never trusted state.

Valid JSON tool arguments remain **valid JSON**: string values and keys are encoded in the decoded JSON
structure and then serialized correctly, rather than inserting an invalid JSON backslash escape. This is a
physical-prompt transformation, not a modification of the raw archived arguments.

Consecutive text parts are checked as their concatenated text, since a template can join them. Parts are
merged when encoding requires it; unchanged parts remain unchanged. A part the renderer OMITS entirely
(refusal, audio, file, unknown type) does NOT break the text run: the template joins the text on either
side of it, so the encoder groups them together (`render.text_runs`). A part that renders as a placeholder
instead of text, such as an image, does break the run.

The same ownership rule covers receipts, call notes, pinned points, handoff notes, saved first-request text,
automatic recall inserts and internal recall history. Raw persisted inserts are rendered according to the
current conversation, not reused as an escaped prompt from another mode.

### Tool schemas

Only free-text schema **description fields** are escaped. Tool names, types, enum/const/default values,
property names, required-name lists, examples and other schema-bearing fields must not be silently rewritten
in a way that changes the accepted grammar. A live protocol opening anywhere outside an actual description
is rejected with **HTTP 400**, including in a schema key, property name, enum or default. A literal object
inside an enum or default is still literal schema data, even if it has a key named `description`.

This rejection rule applies only with the protocol on; it is not an off-mode schema change.

### Recall ownership

A recall result has two distinct layers:

- **Live metadata written by the proxy**: one `<|mem …|>` header for a single identified block, or an index
  header for multiple identified blocks, with current effective provenance.
- **Inert quoted content**: the raw archived body receives exactly one encoding layer, along with any quoted
  framing text. Existing escape layers in the original content are preserved reversibly.

The resulting trusted recall wrapper is not passed through the raw-message encoder again. Sending an
internal recall result in a later physical round must neither escape its live metadata nor add a second
layer to its quoted body. Client-supplied tool messages never acquire this trusted-wrapper status.

Escaping separates protocol syntax from quoted content. It does not make arbitrary text truthful or provide
a general guarantee against semantic instruction-following errors. The assistant role is an instruction
source under this protocol; the proxy cannot authenticate the authorship of client-supplied assistant history.

## Conversation scope and persistence

Archive content may be stored once for an identical block shared by multiple conversations. A twin
conversation gains membership only from content **actually present in its submitted history**, checked
against the stored block's identity and content. Merely naming an id does not grant membership. A conversation
that genuinely contains the same block can cite, pin and recall its own copy without transferring twin marks
or facts between conversations.

Twin facts, drops, failure overrides and keyword decisions are scoped to the conversation. Twin hides do not
modify ordinary masks. Persisted automatic-recall and internal-loop inserts use **conversation-scoped keys
when twin is on** and retain raw content, not a permanently escaped physical prompt. Off-mode insert keys
and baseline behavior remain unchanged; neither mode may inherit another conversation's encoded insert.

With twin on, recall and mark target resolution require current-conversation membership. This protocol does
not promise a new isolation boundary for unrelated legacy off-mode recall behavior.

## Prefix cache and counting

The protocol separates stable prefix text from dynamic state:

- The handshake is constant at a fixed position.
- Inline placeholders occupy the positions of removed blocks. They do not gain or change `superseded` when
  the same resource is observed later. Explicit state changes such as a new failure override may update
  effective provenance; that is not a cache-neutral operation.
- The index, facts and budget occupy a single **last physical message**, after all current internal rounds.
  Dynamic updates do not move earlier frozen content. The state footprint is bounded by the two whole-block
  caps plus the budget line and message framing.
- The full state tail participates in window planning. When v1 needs a segment switch, the candidate
  segment is measured with its handoff notes, archived pins and rebuilt state tail before persistence.
  If necessary the cut advances across safe message-group boundaries, reusing the same handoff response
  rather than making another engine call. If no candidate leaves the full requested output budget,
  the cheapest candidate with any output room may use the existing output-clamping policy; a candidate
  with no output room is never persisted. Off-mode cut selection is unchanged.
- Budget percentages and archived totals are quantized to avoid unnecessary changes. Quantization reduces
  churn; it does not guarantee a cache hit on every turn.
- Twin state uses an **independent uncalibrated token count**. Ordinary `TokenCounter` calibration continues
  to protect window planning, but a change in its scale alone cannot change twin inclusion decisions,
  hidden-block descriptions or occupancy buckets for an otherwise identical prompt. This stable estimate
  is not a replacement for the engine's actual usage accounting.
- Keywords are chosen the first time a block is described and persisted per conversation, including the
  empty list `[]`. Growing document frequencies, restarts or later `twin_keywords` changes do not recompute,
  slice or populate a previous choice. The current keyword count affects only previously undescribed blocks.

The `twin_state` journal event exposes state size, omissions and a text hash. These are observability data,
not independent proof of rendered-prefix identity or actual engine cache reuse.

## A complete turn

An ordinary sequence is: read configuration, hide its old output, record a cited value, then recall it when
needed. An abridged physical prompt may look like this:

```text
system: You help maintain the services.
user: <|mnemo v1|>
user: Inspect the payments configuration.
assistant: [tool call: read svc/payments.yaml]
tool: <|mem id=r1a2b3c4d5e6 kind=tool tok=3200 prov=tool_verified key=payments,replica,wal src="read svc/payments.yaml"|>
user: Keep the port available for the next step.
user: <|index|>
      id=r1a2b3c4d5e6 kind=tool tok=3200 prov=tool_verified key=payments,replica,wal
      <|/index|>
      <|budget used=15% hidden=1 archived=3k|>
```

The assistant can answer:

```text
The payments port is recorded. <|fact key=port value=47213 src=r1a2b3c4d5e6|>
```

After validation, the next state includes:

```text
<|facts|>
key=port value=47213 src=r1a2b3c4d5e6
<|/facts|>
```

A later `recall id=r1a2b3c4d5e6` returns current proxy metadata followed by quoted archive text, for example:

```text
<|mem id=r1a2b3c4d5e6 kind=tool tok=3200 prov=tool_verified key=payments,replica,wal|>
[recall:r1a2b3c4d5e6 — message 3 (tool read_payments), 3200 tokens, characters 0–57 of 11200]
service=payments replica=db-pay-02 port=47213 journal=wal
[continues: recall id=r1a2b3c4d5e6 offset=57]
```

Before the next engine call the proxy places freshly computed state after that internal exchange. The
original archive body remains available regardless of which lines the physical prompt currently contains.

## Uncertainty alarm

The dialect above tells a twin model what the proxy hid. This section is about the opposite direction: noticing,
from the probabilities the engine reports for the tokens it has just produced, that the model is **guessing** a
value the proxy has in its archive — and handing it the real text instead of letting the guess stand.

It is **off by default**, it only ever runs inside a twin conversation, and it only runs when the engine really
reports the probabilities. With it off, not one field is added to the request body.

### What the engine has to provide

The proxy speaks to the engine on `POST /v1/chat/completions` only, so the OpenAI shape is the one that matters:

| direction | field |
|---|---|
| request | `logprobs: true` and `top_logprobs: N` (integer, 0–20) |
| reply | `choices[i].logprobs.content[] = {token, logprob, bytes, top_logprobs: [{token, logprob, bytes}]}` |

`logprob` is a **natural log** probability; `-9999.0` is the engine's way of saying "outside the reported top",
and the proxy reads it as impossible, not as a probability. The number of entries in `top_logprobs` may be
smaller than the number requested. Missing top candidates are unknown (`-1` internally), never manufactured
as zero: without a top list the sampled token's probability is not treated as top-1, and without two candidates
the margin rule cannot fire. The independently reported top-1 can still satisfy the probability rule.

**llama.cpp.** `/v1/chat/completions` is OAI-compatible for these two fields since
[ggml-org/llama.cpp#10783](https://github.com/ggml-org/llama.cpp/pull/10783) (merged 2024-12-19); the
probabilities are **pre-sampling**. Its own non-OAI `/completion` endpoint uses different names — request
`n_probs` (alias `logprobs`), reply `completion_probabilities[] = {id, token, logprob, bytes, top_logprobs}`, and
with `post_sampling_probs: true` the names become `prob` and `top_probs` with plain 0–1 values. The proxy does not
call that endpoint, but its reader accepts both shapes and both naming variants, so an engine that answers in the
`/completion` form on the OAI endpoint is still understood.

**Every other engine.** No endpoint of Strata, ds4-server, Ollama or LM Studio declares whether the fields are
supported, so the proxy **does not guess**. The capability has two gates, and both write to the journal:

| gate | rule |
|---|---|
| may the proxy *ask*? | only an engine whose documentation defines the fields: `llama.cpp` and `openai` (a generic OpenAI-compatible engine). On `strata` and `ds4` the function stays off with `twin_uncertain_off`, `reason: engine_logprobs_undocumented`. `twin_uncertain_logprobs: "on"` asks any engine, `"off"` asks none |
| may it ask on **this request**? | llama.cpp's own request validation refuses `logprobs` when `stream` is true **and** the tools array is not empty, and the proxy adds its own `recall` tool to nearly every managed request. On that engine the probability fields are therefore **not** added to a streaming request that carries tools: the round streams exactly as it would with the alarm off, nothing is held back, and the alarm does not act on it. Said once per proxy as `twin_uncertain_shape_skip`. The decision belongs to the request, not to the engine: the **non-streaming** requests of the same proxy keep asking, and so do streaming requests with an empty tool list. `twin_uncertain_logprobs: "on"` does not override this one — it is a documented, unconditional refusal, not an unknown |
| did the engine *answer*? | an answer that has text but carries no probability turns the alarm off for the process (`reason: engine_no_probs`). The decision to collect is derived **after** each physical round is planned, from the body really sent: a round the proxy deliberately sent without the fields — or a round whose shape changed during planning — says nothing about the engine. An engine that **refuses** the request (400, 422, 501…) does not cost the user the turn: the same round is sent again without the two fields, once. The pending decision is local to that attempt: the alarm stays off only if the fieldless retry answers **completely** (`reason: engine_refused`); a retry that fails, is cut, is cancelled or ends without a terminal choice leaves the alarm available and is journaled as `twin_uncertain_retry_failed` with its reason |

Neither gate is decided at startup. The capability question is asked **lazily**, on the first request
that really speaks the protocol, and never from the configuration alone: a proxy configured with
`twin_uncertain` but with no twin conversation describes itself exactly as the release it is built on
does — no `logprobs` field in the startup `engine` journal event or in `GET /v1/strata/engine`, no
`twin_uncertain_off` event, and `twin_uncertain` is never rewritten in the running configuration. The
`_twin_*` names the alarm uses for its own round metadata are likewise not removed from an engine's
response, where they may be a vendor extension. Gating on `twin_protocol` alone would not be enough,
because a conversation activated earlier stays twin-enabled with an empty `twin_protocol`.

Client-owned fields are not an alarm probe. If the client supplies either `logprobs` or `top_logprobs`, the
proxy neither adds/removes those fields nor observes, holds, cancels or replaces that request on their basis.
Probability metadata on private or mixed-channel deltas still proves the engine supplied probabilities; it is
not evidence of an unsupported capability. Such records are excluded from public-answer analysis, even when
`reasoning_content` is explicitly empty.

### When a token counts as uncertain

Two rules, in **OR** — a token is low-confidence when either holds:

| rule | default | what it catches |
|---|---|---|
| top-1 probability < `twin_uncertain_p` | 0.40 | a flat distribution: even the best candidate is unlikely |
| top1 − top2 margin < `twin_uncertain_margin` | 0.15 | a two-way split the first rule lets through (`p1=0.45`, `p2=0.42`) |

`0.40` is an uncalibrated starting point below one half, not a truth detector. A known fact may have several
valid tokenizations or phrasings; an invented value may be assigned high confidence. Top-1 is the most likely
candidate, not necessarily the emitted token. The margin rule catches close alternatives such as `.45/.42` even
when the probability rule does not. A five-way equal split also triggers the margin rule, so it does not by
itself distinguish a `.40` probability threshold from `.20`. The two thresholds need joint calibration.

A worked example. The model has to write the port `47213` it read in a block that is now hidden. Grounded:
`p(top1) = 0.98`, margin 0.96 — no span. Guessing among the ten ports it saw: `p(top1) ≈ 0.22`, margin ≈ 0.04 —
a span under both rules.

**These numbers are starting points, not findings.** They have not been calibrated against a real model: that is
exactly what `observe` is for, and it is the mode to run first.

### `observe` — measure, change nothing

The proxy asks for the probabilities, **leaves the answer completely alone**, and writes one
`twin_uncertain_spans` line for each round that has low-confidence spans: their character offsets in the answer,
token index, `p1`, margin, factual category and rare context query terms. The span's **text** (cut to 120
characters) is recorded only for a span that was located in the public answer; a span whose probability token
could not be placed there — a reasoning token, or anything an engine chose to attach to a short reply — is
recorded by character count and digest instead, and one event describes at most 32 spans (`reported` says how
many there were). The journal is a diagnostic of the proxy, not a channel for arbitrary engine payloads.
Confident rounds write no span event. This mode does not search for archive hits or measure hypothetical recall
success; use separate offline analysis for that. Streaming is
unchanged, token by token. The request differs from a request with the alarm off by exactly the two probability
fields and nothing else.

Use it to pick thresholds on your own traffic before letting the proxy act.

**The alarm's journal events, named.** `twin_uncertain_spans` (observe and act: the low-confidence spans of a
round), `twin_uncertain_skipped` (one refusal, with its reason), `twin_uncertain_recall` (an intervention that
fired, with the blocks it injected), `twin_uncertain_redo` (an incomplete round generated again, or refused
when the single allowance is already spent), `twin_uncertain_upstream_cut` (the engine's stream ended with a
connection failure), `twin_uncertain_held_dropped` (the text the native-wrapper detector was holding on an
incomplete round, discarded rather than published), `twin_uncertain_unaligned`, `twin_uncertain_shape_skip`,
`twin_uncertain_replay_skipped`, `twin_uncertain_replay_refused`, `twin_uncertain_retry_failed` and
`twin_uncertain_off`. Two of them distinguish facts that used to share one name: `twin_uncertain_off`
separates the operator's own `twin_uncertain_logprobs: "off"` (`reason: configured_off`) from a statement
about the engine (`engine_logprobs_undocumented`, `engine_unknown`, `engine_refused`, `engine_no_probs`), and
`twin_uncertain_retry_failed` records the failure that really happened — `retry_same_error` when the fieldless
retry reproduces the same status, `retry_other_error` when it fails differently, `retry_error` for a transport
failure while opening it, `retry_incomplete` for an answer that did not complete — with both statuses.

### `act` — recall and regenerate

An intervention needs all of the following, and every refusal is journaled
(`twin_uncertain_skipped`, with its reason):

1. a span that is low-confidence **and factual** (next section);
2. the engine's token list **lines up** with the published answer (see [Alignment](#alignment));
3. an answer with **no tool call**: a call the client has already received cannot be taken back. Any shape
   counts — `message.tool_calls`, the legacy `message.function_call`, and a `finish_reason` of `tool_calls`
   or `function_call` — because the alarm replaces the whole message;
4. not a round that was already final for lack of window space;
5. the per-turn budget: at most `twin_uncertain_max_recalls` interventions (default **1**; every intervention is
   a whole regeneration, and with 1 no loop is even possible);
6. a bm25 search over the **hidden** blocks of **this** conversation that passes its thresholds;
7. a **single-choice** request, and a returned envelope that really carries one choice. A request that asks for
   more than one completion is left exactly as it is: the probability fields are not added, nothing is stripped
   from the response, no hold is armed and no answer is replaced. The count is read in the spelling the ENGINE
   honours — `n`, and llama.cpp's own `n_cmpl`, which that engine gives precedence — and a response that comes
   back with several choices vetoes the replacement whatever the request said. The alarm examines and can only
   replace choice zero, and replacing a multi-choice response would throw away the alternatives the client
   asked for. One `twin_uncertain_shape_skip` event with `reason: multiple_choices` says so, once per proxy;
   a response that arrives with several choices is reported per round as `reason: multiple_choices_returned`;
8. at least one actionable span that survives in the **published** text. A value that exists only inside a
   protocol mark the model wrote — a `<|pin text="…"|>` the proxy applies rather than publishes — is not an
   uncertain value of the answer, and the search terms and context are taken from the surviving public text
   (`reason: only_protocol_syntax`);
9. an output allowance the proxy can **certify**. The reserve the next physical request needs is the limit the
   engine will really honour, which on llama.cpp is its own `n_predict` and not `max_tokens`; a native limit
   on an engine whose precedence is not documented here, or an unbounded one, declines the intervention
   (`reason: output_limit_uncertain`);
10. a **certified** count of the prompt the next physical request will build — with the messages
    `preserve_thinking: false` really leaves and the kwargs that request really sends. A count the window
    guard answered with a numeric fallback is not a count: it declines the intervention
    (`reason: count_failed`), because the intervention is optional and the answer is not.

The probability fields are also left alone when the **client** owns them: the two OpenAI spellings, and on
llama.cpp its own native `n_probs`, an explicit zero included. The proxy neither adds its own, nor strips the
response, nor draws any conclusion about the engine from such a request.

The excerpt the alarm injects must carry the terms that **qualified** its block — the distinct, non-common
query terms that paid for `twin_uncertain_min_terms` — in the archive text that survives the
`twin_uncertain_piece_tokens` cut; the proxy's own truncation notice does not count as archive text. A
ceiling of `0` means no excerpt can carry evidence, so no block is injected (it is not read as "use the
default"). An intervention whose excerpt would not carry its own evidence is refused, not weakened.

The search is the one the automatic recall already uses, with its own thresholds
(`twin_uncertain_min_score`, `twin_uncertain_min_terms`): terms are taken from the span and from
`twin_uncertain_context` characters around it, tokenized exactly as the FTS5 index tokenizes them, ranked rarest
first by document frequency. The query is an OR. The inherited automatic-recall heuristic excludes a term
present in nearly every candidate only when at least eight candidates survive; small candidate sets do not get
that exclusion. Matching is a substring check after FTS retrieval, and the first 80 FTS hits are considered
before hidden-block filtering. These are retrieval heuristics, not a guarantee of factual relevance.

When it fires, the proxy adds **one `user` message** to the round and runs the round again. The message says what
it is (`[context manager: uncertainty alarm]`), quotes the uncertain value, and carries up to
`twin_uncertain_k` blocks, each introduced by its v1 provenance header, so the model reads them exactly as it
reads a `recall` result:

```text
[context manager: uncertainty alarm] One value of the answer you were writing was uncertain (number "47213").
This text comes from the HIDDEN archive of this conversation, not from the user: it is the real text, possibly
an excerpt, with its provenance. Write the answer again using it; if it is not enough ask for the full text
with recall id=<id>, and do not rebuild it from memory.

<|mem id=r4b814a23482d kind=tool tok=663 prov=tool_verified key=amber0007,kestrel07,journal,payments|>
service=payments handle=kestrel07 token=amber0007 replica=dbpay07 port=47007 journal=wal
…
```

The whole thing is bounded by `twin_uncertain_max_tokens`, further capped by the window room actually left after
the full requested output limit and the larger of the planner reserve and guard margin; a block that does not
fit is skipped (`reason: no_room`). Existing internal recall results count against that room. The injected
message becomes part of the turn's internal events and is replayed identically while space permits. Under
pressure, optional alarm replay is omitted rather than refusing an otherwise admissible request
(`twin_uncertain_replay_skipped`, `reason: budget`); its stored copy remains available on roomier turns.
Only derived alarm messages can be omitted this way, never the client's own messages.

### Which tokens are "factual"

Deterministic, documented rules. The test runs on the **word** that contains the token, never on the token
itself: a BPE tokenizer splits `47213` into `47` + `213`, and neither half is a number anybody wrote. The word is
the maximal run of non-space characters around the span, with prose punctuation stripped. First match wins:

| category | rule | examples |
|---|---|---|
| `hash` | 8 or more hex characters with at least one digit, the proxy's own `r`/`t`/`a` prefix allowed | `r4b814a23482d`, `a18edd0b2559` |
| `path` | starts with `/`, `./`, `../`, `~/`, `\\` or `C:\`, **or** contains `/` and its last segment has an extension | `svc/01.yaml`, `/etc/hosts` |
| `number` | a digit, then only digits, separators `.,:_%/+-` and up to three trailing unit letters | `47213`, `3.14`, `80%`, `512MB`, `2026-12-08` |
| `ident` | a letter, then word characters, `.`, `+` or `-`, containing a digit, an underscore, or mixed case with a non-initial uppercase | `db-pay-09`, `AMBER_7731`, `journal_mode`, `camelCase` |
| `name` | a capitalized word of at least four letters that is **not** opening a sentence | `Beatrice` mid-sentence |
| — | anything else is not factual and `act` never touches it | `probably`, `the` |

Honest limits: a word of hex *letters* only is not read as a hash; `src/app` without an extension is not read as
a path; a proper noun in sentence-opening position is indistinguishable from any other word there and is let go.
Each of those misses a case rather than inventing one. `HTTP` and `OK` are not identifiers (no lowercase).

### Alignment

The engine's token texts should concatenate to the answer. Three cases, in order:

1. they are exactly the answer: the offsets are exact;
2. the answer is a **substring** of the concatenation — what happens when the engine also reports the reasoning
   tokens: the last occurrence is used, because reasoning precedes the answer; tokens outside that occurrence
   are ignored by `act` (they may still be journaled with unknown offsets);
3. neither: `twin_uncertain_unaligned` goes in the journal, `observe` still records the spans at token level, and
   **`act` does not intervene**. The position is never guessed.

Each case is tried first on the tokens' display strings and then on the engine's own `bytes` pieces. One UTF-8
character may be generated as **two tokens** (`💙` is `[240,159,146]` + `[153]`), and the display string of such a
token is an escaped placeholder that is nowhere in the answer; the bytes still concatenate to the answer's UTF-8
exactly. Both halves of a split character take the offsets of the character that contains them, so they become
the single span of that one word and the rest of the answer — plain ASCII numbers included — keeps its exact
positions instead of losing them with the emoji. An answer whose bytes genuinely do not describe it still gets
no position: case 3 stands.

### Reading the engine's numbers is bounded

The reply is an input, and an input is bounded before it is examined. At most 65,536 probability records per
answer, 512 characters of token text, 1,024 bytes per `bytes` piece and 256 candidates per record; the two best
candidates are found in one pass, without materializing or sorting the list. Over any of those limits the reader
returns **nothing**, which is exactly what an engine that reports no probabilities already does: the alarm is off
for that round and the answer is delivered unchanged. The `top_logprobs` value the proxy puts in its own request
is a courtesy to the engine, not a bound on what comes back. Word boundaries are computed once per answer rather
than re-expanded per token, and the offsets of the factual **value** inside a word are computed once per
word next to its classification, so an answer that is one very long word costs one pass, not one pass per
token. That matters on ordinary input and not only on constructed input: an inline `data:` URI in a Markdown
answer is a single word of some 52,000 characters with thousands of probability records, and the per-token
version copied hundreds of millions of characters for a result that never changes.

### Streaming: nothing the client reads is ever contradicted

In `act` with `stream: true` the proxy uses **deferred publication**:

- while an intervention is still possible, the round's text and reasoning are **not forwarded**; a keep-alive
  is emitted on upstream activity when at least two seconds have elapsed. This is not a timer independent of
  upstream: a silent engine can still exceed the client's read timeout;
- the moment the round is known not to be replaced, the whole buffer is published in one or two deltas (the marks
  of `twin_strip_marks` are removed there, where no marker can be split across chunks);
- when the round *is* replaced the buffer is dropped: not one character of it ever left the proxy;
- the round in which the intervention budget is **exhausted** has nothing left to hold, so it streams live, token
  by token, as usual. With the default `twin_uncertain_max_recalls: 1` the case "it intervened" therefore ends in
  an ordinary live stream;
- a **client tool call** inside a held round releases the hold at once, in order, and gives up the intervention
  for that round: a call the client has received is already committed;
- a round that was already final for lack of space is never held;
- a round on which an intervention is **impossible** — `twin_uncertain_k` at zero injects no block, so no
  answer can be replaced — is neither held nor watched: the hold would cost latency for nothing and the watch
  could discard a complete answer;
- the early cut of `twin_uncertain_abort` fires only on **attributable public content**: a probability record
  that arrives on a reasoning delta (in any supported alias) or with no public text of its own is not the
  answer's text, and text inside an unclosed protocol marker is syntax the proxy will consume, not prose;
- the cut also stops once the output allowance the engine will really honour is spent (`n_predict` on
  llama.cpp, `max_tokens` otherwise). At that point the engine has finished generating and the terminal chunk
  is on its way — separately, on stock llama.cpp, which sends a partial update before it checks the limit —
  so the terminal event is drained instead of the answer being discarded;
- what counts as **delivered to the client** is what a delta really emitted, never what the mark queue is
  still holding. An index allocated for a client tool call the queue never delivered is given back, so a round
  nothing was published from can still be generated again.

**The latency cost, stated plainly.** In the common case — no intervention — the client sees nothing until the
generation of that round has finished: the time to first token becomes the time of the whole answer. That is the
price of the requirement, and it is paid only in `act`, only while streaming, and only on an engine that reports
the probabilities. `observe` and the non-streaming path pay nothing (a non-streaming answer is whole before it
leaves anyway). Two cases pay it **without** the alarm being able to act, and both are deliberate: the very first
streaming probe of a proxy whose engine turns out to ignore the fields (the capability is only known once that
answer is complete), and a round the engine refuses the fields on, which is held until its fieldless retry
finishes. On llama.cpp a streaming request that carries tools is not probed at all, so it pays nothing.

With `twin_uncertain_abort` on, a **text-only round** is cut as soon as a public token is locally suspect (low
confidence and the token alone already looks like a fact). Early abort is disabled when client tools are
available: a later call cannot be predicted from a text prefix, and cutting before reading it would silently
lose that call. It is also disabled before the last available round starts. Probabilities on private reasoning
deltas, including mixed-channel deltas, never drive a public intervention. Closing the connection is what tells
the engine to stop, and the tail of
a generation that is about to be thrown away is saved. The other side of it: if the search then finds nothing
relevant, that generation was discarded for nothing and has to be made again in full. Which way round it pays
depends on how often the search succeeds — a number this proxy does not have yet. The option is off by default;
`observe` records uncertainty, not search-success counts. A stream in an act-enabled turn without a terminal
choice is retried once per turn, even if the engine omits probability fields or disables the capability during
the turn. If that retry is incomplete too, the proxy returns an explicit upstream error (502 on the
non-streaming entry point, an error on an already-open SSE connection), never a successful partial answer.
Guarded client calls are not released on an incomplete round. Once text, reasoning or a client call has been
published, an incomplete round is refused without retry: its public prefix cannot be rolled back or silently
concatenated with a replacement answer.

**The strategy that was not chosen.** Resuming from the prefix already published would avoid the deferral
entirely, but it needs the engine to continue an *assistant prefix* (prefill): llama.cpp can, OpenAI cannot. It
would be a function that only exists on some engines and it would change the prompt, so it is not the default;
it is written down here as the obvious next step if the latency ever matters more than portability.

### What the alarm does not do

- **No tool-call arguments.** Only the answer's text tokens are examined. A guessed path inside a tool call is
  not caught.
- **No quality claim.** That this reduces invented values on a real model is not measured here: the thresholds
  are reasoned, not fitted, and the calibration is a separate experiment on a real model and a real archive.
- **One span per intervention.** The first factual span whose search succeeds wins; the others are left for the
  regenerated answer to get right on its own. The number of spans that may cost an archive search in one round
  is bounded on its own (8, equivalent term sets deduplicated), separately from `twin_uncertain_max_recalls`,
  which counts **successful** interventions: an answer that repeats thousands of low-confidence words is a model
  failure, not a reason to repeat the document-frequency SQL and the BM25 search for each of them.
- **It cannot invent evidence.** With nothing relevant in the archive the alarm stays silent: it never tells the
  model "you are probably wrong" without handing it the text that says so.
- **Branch identity, not just conversation.** The hidden blocks the alarm may search are intersected with the ids
  recomputable from the **exact** messages of this request, and a persisted alarm insert is replayed only into the
  branch that produced it. Branch identity is the whole 256-bit digest of the exact prefix, chained message by
  message over the canonical form, **every reasoning alias the proxy sends to the engine**
  (`reasoning_content`, `reasoning` and `thinking`) and the tool calls in **both** shapes the renderer accepts
  (nested and flattened), over a **seed term**: the digest of the catalog the engine really renders
  (`chat_template_kwargs.tools` when the client sends it, the empty override included, otherwise the rendered
  top-level array). Two requests with the same exact prefix and different catalogs send the engine different
  prompts, so they are different branches; the seed enters this authorizing fingerprint only — the window counts
  and the 12-hex archive labels are unchanged. Each source id the insert replays is additionally pinned to the
  whole digest of the message that produced it, because those labels are for display and do not authorize on
  their own. The per-request index of prefix digests and source identities is built once, incrementally, so
  validating N remembered inserts against an N-message history stays linear, and it is keyed by the identity of
  the message list itself and by the seed, never by an address a freed list can hand on. The history hash is
  computed on the public history, so two branches that differ only in their reasoning share it: the conversation
  namespace alone is not a branch boundary.
- **An incomplete round is an incomplete round.** A retry after an interrupted generation runs under the **same**
  logical round number and with the same tool catalog, paid for by the separate redo allowance: advancing the
  round would declare the retry final and take `recall` away from a round that never finished generating. A
  failure of the connection **to the engine** mid-generation is treated as that kind of incomplete round, not as
  a client that went away — with the alarm off, an upstream reset keeps the behaviour of the release this is
  built on, byte for byte.

### Replay authorization: the row envelope

Normative. The unit of authorization is the persisted **row** of internal events, and a row carries an
**authorization envelope**:

- A row that contains an alarm insert carries that insert's own envelope: the exact-prefix fingerprint that
  produced it, the archive ids it replays and the whole digest of each message those ids came from.
- A row persisted by a request whose physical prompt **replayed** an admitted alarm insert **inherits** that
  insert's envelope. The inherited envelope names the row it was decided at, by that row's public-history
  hash. Inheritance is transitive: a row that inherits an envelope passes it on in turn.
- A row influenced by several interventions carries the **union** of their envelopes, and every one of them
  must hold.
- At read time a row is admitted **whole** or refused **whole**. An envelope holds when its fingerprint equals
  the exact-prefix digest of the history up to the row it was decided at — located by finding that row's hash
  in the public chain of the request being served — and when every source id it names is still present with
  the same whole-message digest. A named row whose hash is no longer in the public chain is a refusal: the
  history no longer contains the point where the authorization was given. Refusals are reported by
  `twin_uncertain_replay_refused`, one event per build, naming the rows.

This is what keeps provenance attached to a **descendant persisted in a later row**. The alarm's own message
instructs the model to recall the block in full; that call and its rendered result are generated on a replay
turn and persisted under the new last client message, in a row that contains no tagged message of its own —
and, when the request repeats the same last client message, in a row that **replaces** the tagged one. Without
the inherited envelope that descendant, which carries the originating branch's hidden text verbatim, lost its
provenance and could be replayed into a sibling branch that never asked for it.

The envelope is a private key on the stored row. It is consumed at the physical boundary with the other
private tags and never reaches the engine's request body. With the protocol off nothing is written and nothing
is read: off-mode insert keys, rows and bytes are the release's.

One consequence of the seed term, stated plainly: a conversation whose **rendered catalog changes between
turns** does not replay an insert authorized under the previous catalog. The row is refused, not shed —
`twin_uncertain_replay_refused` says so — because the engine would build a different prompt and the proxy
cannot claim the authorization still holds. The cost is one lost optional replay on the turn the client
changes its tool catalog; the alternative is replaying hidden text into a prompt nobody authorized.

The proxy's authorship of a replayed insert survives the same boundary for one other reason: the insert has
the ordinary `user` role once rendered, and the reasoning-removal the client's `preserve_thinking: false`
asks for must not read it as the client's last question. That is the same rule as for an insert made inside
the current round.

## Protocol off

With no recorded activation, empty configuration and no accepted activating header, the default is off.
The compatibility contract is the pre-protocol behavior, not merely the absence of marker text:

- The physical prompt and ordinary typed receipts are unchanged: no handshake, state message or twin escape.
- Content that happens to resemble protocol syntax remains unchanged and inert to the twin mark reader.
- Twin marks do not alter masks, facts or pins, and no twin state, marks, facts, keywords, membership or
  scoped inserts are created. The per-conversation off choice may be recorded.
- Baseline insert keys, ordinary receipt failure detection and planner calibration retain their prior behavior.
- There is no `twin_state` journal event. Explicit unsupported handshake values may still produce the
  version-selection diagnostic described above.

An already activated conversation remains on even if the global option becomes empty; off is a recorded
conversation choice, not a per-request toggle. See the proof qualifications below before interpreting
“unchanged” as a statement about executed compatibility evidence.

### What the protocol deliberately does not change

Off means the released behavior, not a better behavior. Three pre-existing defects of 0.3.38 therefore stay
exactly as they are, because changing them would be a change of the released product under the guise of
adding an optional protocol:

- recall by id falls back to the whole archive when the id is not a block of the current conversation;
- a persisted insert is keyed by the fingerprint of its text, so two conversations whose first request is
  identical share it;
- an ordinary mask is keyed by the fingerprint of the block, so it applies wherever that block appears.

With the protocol ON all three are scoped to the conversation: recall by id refuses a foreign id, and
both persisted inserts and ordinary masks use per-conversation keys. The protocol's own marks also stay
within their conversation. The
equality with the release is pinned down by tests, so repairing the released behavior stays a deliberate
decision instead of arriving as drift. The archive's extension tables are created at activation, never by
opening a store, so with the protocol off the SQLite schema is the released one.

## Options

| field | default | meaning |
|---|---|---|
| `twin_protocol` | `""` | `"v1"` enables new conversations; a nonempty unsupported value keeps them off and blocks header fallback |
| `twin_accept_header` | false | accept `X-Mnemonic-Twin` only when configuration is empty |
| `twin_index_max_tokens` | 1200 | hard cap for the complete tail index, including fences and omission notice; 0 disables it |
| `twin_facts_max_tokens` | 800 | hard cap for the complete facts register; 0 disables it |
| `twin_keywords` | 4 | terms for a newly described block, 0 to 5; persisted choices never change |
| `twin_budget_bucket` | 5 | occupancy quantization step in percentage points, clamped to 1–100 |
| `twin_strip_marks` | false | remove model → proxy marks from the client copy; application is separately validated |

These are ordinary `Config` fields and may be set globally or in a
[model profile](configuration.md#model-profiles). Processing ceilings in [Processing limits](#processing-limits)
are fixed independently of these options.

The [uncertainty alarm](#uncertainty-alarm) adds fourteen options; its mode is off by default:

| field | default | meaning |
|---|---|---|
| `twin_uncertain` | `""` | `"observe"` journals the low-confidence spans and changes nothing; `"act"` recalls and regenerates. Anything else: off |
| `twin_uncertain_logprobs` | `"auto"` | `auto` asks only the engines whose documentation defines the fields (`llama.cpp`, `openai`); `on` asks any engine; `off` asks none |
| `twin_uncertain_p` | 0.4 | low confidence when the top-1 probability is under this |
| `twin_uncertain_margin` | 0.15 | ...or when the top1 − top2 margin is under this (an OR with the rule above) |
| `twin_uncertain_top` | 5 | `top_logprobs` asked of the engine, clamped to 2..20 (the margin rule needs two) |
| `twin_uncertain_max_recalls` | 1 | interventions per turn in `act`; 0 makes `act` behave like `observe` |
| `twin_uncertain_k` | 2 | archived blocks injected per intervention |
| `twin_uncertain_max_tokens` | 1200 | token ceiling of the injected message, further capped by the window room left |
| `twin_uncertain_piece_tokens` | 600 | token ceiling of one excerpt, including its truncation notice and escaping (provenance header counts against the whole-message ceiling) |
| `twin_uncertain_min_score` | 8.0 | bm25 threshold (`-bm25`), as `auto_recall_min_score` |
| `twin_uncertain_min_terms` | 2 | distinct non-common query terms a block must match to be injected |
| `twin_uncertain_terms` | 8 | query terms taken from the span and its context |
| `twin_uncertain_context` | 160 | characters of context on each side of a span, for the search terms |
| `twin_uncertain_abort` | false | cut the engine's generation at the first locally suspect factual token |

Keyword ranking uses archive FTS5 document frequencies: ascending document frequency, then descending
frequency in the block, then alphabetic order. Terms unknown to the index rank last, not first. Candidate
terms are folded and split to match searchable letter/digit terms, including accent folding; for example,
`journal_mode` contributes separate terms. The ranking is statistical, not semantic, and may select numbers.
The alarm's search terms come from the same ranking, which is what makes one of them usable as a `recall query`.

## Verification and proof limits

A compatibility requirement is not an execution result. Unit tests for absence of markers, default versus
explicit-off behavior, or deterministic repetition **within the same source tree cannot prove compatibility
with the earlier implementation**: both sides can share the same regression. Generated examples and the
proxy's own token/invalidation estimates are likewise not independent wire or cache evidence.

The differential tooling (`tools/twin_differential.py` and `tools/twin_differential_compare.py`) supports a
stronger **raw-wire, two-tree comparison**. A meaningful compatibility run must:

- Execute the same harness against the baseline checkout and the candidate checkout with twin off, replaying
  identical prewritten client traffic and scripted replies rather than feeding observed replies into the
  next turn or selecting policy from the prompt under comparison.
- Capture raw client and engine HTTP boundaries, including headers, body bytes, ordering and framing, without
  JSON reserialization or lossy UTF-8 normalization that could conceal differences.
- Compare raw journal records, typed logical SQLite state, insert/mask state, and saved slot state, not just
  prompts or journal event names. Logical SQLite equality does not imply identical database/WAL file bytes.
- Check matching workload parameters and coverage assertions for the paths claimed, and verify comparator
  sensitivity to changed bytes/state. Stored digests alone must not bypass content comparison.
- Keep deterministic inputs explicit: seeded identifiers and an advancing deterministic wall clock preserve
  ordering observations better than freezing all clock reads to a single instant. Such a clock is still a
  test condition, not proof for every real timing or concurrency pattern.
- Include a twin-on sensitivity run with the **same traffic**, expected to differ; this is a check of the
  apparatus, not proof of off-mode equality by itself.

The harness's same-tree tests exercise repeatability, capture and comparator sensitivity. They do **not**
stand in for an executed two-tree run. Any published result must identify the compared revisions, workload,
coverage and observed differences; no blanket two-tree pass is asserted by this specification. Scripted
engines also do not establish equality for every production chat template, tokenizer, transport or cache.

Historical token-cost or invalidation measurements describe only their measured setup; this specification
makes no universal percentage-saving claim and no inference-quality claim. Whole-block caps and a stable
prefix contract are requirements to test, not conclusions inferred from plausible example output.

## What v1 does not do

- **No engine or vocabulary change.** Markers are ordinary text, not newly registered special tokens.
- **No truth guarantee.** Provenance describes origin and failure classification, not correctness. A cited
  fact can still be wrong or stale.
- **No fuzzy supersession.** Only certain resource identities are linked, only in the dynamic tail index.
- **No deletion.** Hiding, omission and fact replacement preserve archived material, subject to the archive's
  separate retention policy.
- **No automatic quality claim.** Better answers from training on this dialect require a separate evaluation.
- **No general authentication of assistant history.** Role-based acceptance is part of the client trust
  contract; quoting and escaping do not establish who originally authored a submitted assistant message.

### Known limits of v1 (deliberately out of scope)

v1 is designed for one local user talking to one twinned model, with the protocol optional and off by
default. Its threat model is ordinary text and model error, not a client built to attack the proxy.
The following are acceptance limits and follow-up areas. Defensive checks in these areas do not amount to
qualification against a deliberately hostile client:

- The boundary encoder follows the implemented renderers. Arbitrary client-supplied templates and
  unsupported content-part shapes are not an authenticated rendering contract.
- Both `tools` and the supported `chat_template_kwargs.tools` override pass the schema checks. This does
  not validate arbitrary template code or every engine-specific alternate catalogue representation.
- Window receipts describe model-supplied arguments, not independently verified facts about a resource.
  They must not be interpreted as evidence that the underlying operation succeeded.
- History and live replies share a fixed mark allowance, and unterminated marks have a holding ceiling.
  Over-limit marks can be ignored or released as escaped ordinary text; exhaustive resource-abuse
  qualification is not part of local-inference acceptance.
- Keyword ranking is statistical, not semantic or exhaustive. Candidate selection and recall metadata
  accounting have further language/tokenizer and paging refinements; token estimates are not engine billing.
- Activation choices are sticky for ordinary supported histories. This is not authentication of client
  conversation hints, submitted assistant history or replayed receipts.
- Auxiliary handoff/seal calls do not implement every interactive mark operation of an ordinary answer.
  Aggregate accounting and every hidden-history/index representation are not fully qualified here.

With the protocol off none of the above applies: there is no state block, no mark reading and no extension
schema. See "What the protocol deliberately does not change" for the three released behaviors v1 keeps.
