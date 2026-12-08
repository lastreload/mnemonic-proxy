# `mode=output`: what the model actually receives, and what to do about it

Read-only measurement of our own production journal, written while the recall scope was being fixed
(card `t_bca283a9`, point 5: measure and propose, no behaviour change). The script is
`tools/measure_output_mode.py`; it opens the archive with `mode=ro` and writes nothing.

## The two shapes of `mode=output`

`Recall2.around` answers `mode=output` in two different ways, depending on the role of the id:

- **id of a tool output (`r…`)** — it returns a **pointer** to the id of the call that produced it, and
  nothing else: `[recall: output id=r… comes from call id=a… of message N (linked)] -> recall id=a…`.
  `results` in the journal is empty, because no archive piece was delivered.
- **id of call arguments (`a…`)** — it lists the outputs linked to those arguments, each **shortened to 700
  characters** by `recall2._short`.

So the full text of an output is reachable only through plain `recall(id=…)`, which pages it
(`recall_max_chars` characters per page, inside `recall_max_tokens`).

## Measurement (production journal of the opencode session, 0.3.23)

Source: the `journal.jsonl` and `archive.sqlite` of the 1 h 32 min opencode session already used in PR #69
(554 requests, one single human prompt). 48 `recall` calls, of which **32 with `id` and `mode=output`**.

| | calls | delivered | behind those ids in the archive |
|---|---|---|---|
| id of an output (`r…`) → pointer | 21 | 134–136 characters each (1 272 tokens in total), `results` always empty | 195 636 characters / 61 269 tokens (20 distinct ids, 186 970 characters) |
| id of arguments (`a…`) → 700-character excerpts | 11 | 12 268 characters (**5.4 %**) | 228 407 characters |

Per call, the excerpt path delivered between 1.7 % and 18.2 % of the linked output; the two largest calls
(two linked outputs each, 110 993 and 52 522 characters) delivered 1 841 and 1 842 characters.

In that session the model never received a full output through this path. Note that at 0.3.23 those ids were
*also* refused by the `idx < max_idx` filter (PR #69), so the two defects overlapped: the fix of PR #69 makes
the ids resolvable, and this one is about *what* resolving them returns.

## Proposal (the coordinator decides)

**A — `mode=output` on an output id returns the paginated text, like `recall(id=…)`** (recommended).
The pointer stays as the header, and the body is the first page of the same text the plain id read returns,
with the usual `[continues: recall id=… offset=N]` line. Measured estimate on the 21 calls above: 47 853
tokens instead of 1 272, i.e. **2 279 tokens per call instead of 61**; 18 of the 20 distinct ids fit whole in
one page at `recall_max_tokens=6000`, two do not (17 458 and 7 958 tokens) and would be paged.
Risks: the window guard (`_fit_result`) already caps each result and, if needed, shrinks the answer budget, so
the prompt cannot overflow; the real cost is that a batch of `mode=output` calls in one round can eat the
round's budget, which is exactly what the batch cap (`_batch_result_cap`) was built for. Cheap to implement:
on `r[3] == "tool"` delegate to `_recall_page` with the pointer as `head_fn` — the path already exists, it is
what `mode=output` + `query`/`offset` does today.

**B — keep the pointer, raise the excerpt of the arguments path** from 700 to `recall_max_tokens`-bounded
pages. It fixes the 5.4 % but keeps the asymmetry between the two kinds of id, which is what made the model
hunt for the id that works (see PR #69). Not recommended on its own.

**C — leave as is and document it.** Defensible only if the tool description tells the model, in one line,
that `mode=output` is navigation and that the text comes from `recall(id=…)`. Today the description does not
say it, and the journal — before this card — could not tell a pointer from an empty result.

In every case the `outcome` field added by this card (`link` for the pointer) makes the choice measurable
afterwards: the share of `link` over `content` is the share of recall calls that returned only navigation.

Maurizio Verde — LastReload
