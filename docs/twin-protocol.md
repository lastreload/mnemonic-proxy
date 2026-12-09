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

Keyword ranking uses archive FTS5 document frequencies: ascending document frequency, then descending
frequency in the block, then alphabetic order. Terms unknown to the index rank last, not first. Candidate
terms are folded and split to match searchable letter/digit terms, including accent folding; for example,
`journal_mode` contributes separate terms. The ranking is statistical, not semantic, and may select numbers.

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
