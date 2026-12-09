# Author: Maurizio Verde — LastReload
"""Server HTTP del proxy (OpenAI-compatibile) davanti a Strata.

    python3 -m ctxproxy.server --upstream http://127.0.0.1:8095 --port 8096 --data ./data

Solo stdlib. Una richiesta alla volta (Strata ha una sola sequenza: serializzare qui evita che due client
intreccino ciclo recall e note).

Streaming: con `stream: true` il proxy chiede a Strata lo stream e inoltra al client ragionamento,
testo e tool call delta per delta. Le chiamate `recall` (interne; alias storico `strata_recall`) non arrivano mai al client: il giro si
chiude lato proxy e il giro successivo continua lo stesso stream. Il ragionamento dei giri di recall arriva al
client (con una riga informativa) e il proxy lo ricorda per tenere stabile il prompt fisico al turno dopo.
Disconnessione del client (Esc in pi): il proxy chiude lo stream verso Strata, che annulla la generazione."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import answerfix, compat
from .core import (LEGACY_RECALL_NAME, RECALL_NAME, REASONING_KEYS, TWIN_ALARM, TWIN_RENDERED, Config, Journal,
                   Manager, Store, TokenCounter, TwinRefused, content_text, is_human_user)
from .nativetools import GRAMMAR_KEY
from .lifecycle import Lifecycle, STOP_BODY, StoppingError, managed, managed_chat
from .paging import guard_msg, is_guarded, receipt_contaminated
from .render import TWIN_STATE, count_images, drop_thinking, redact_images, redact_text, template_kwargs
from .savedstate import select_model
from . import twin as twinp
from . import uncertain
from .upstream import Upstream, UpstreamError
from .window import (ALL_BANDS, CALL_ALLOWANCE, FINAL_NOTE_EN, FINAL_NOTE_IT, LIMIT_NOTE_EN, LIMIT_NOTE_IT,
                     NO_ROOM_EN, NO_ROOM_IT, NOTICE_MIN, RESULT_MIN, RESULT_R, SEARCH_BANDS, SearchState,
                     PromptCountError, WindowExceeded, WindowGuard, _text as _txt, clean, conclusion, idents,
                     pieces, remove_piece, removal_entry, removal_order, set_mt, sources_from_meta)

LIMIT_MSG = ("{rn}: limite di ricerche raggiunto per questa risposta. Non chiamare più "
             "{rn}: rispondi ora con le informazioni già recuperate (o di' che non le hai).")
LIMIT_MSG_EN = ("{rn}: search limit reached for this answer. Do not call {rn} again: answer now with the "
                "information already retrieved (or say that you do not have it).")
# 0.3.6: the last new final attempt (thinking off) answers the internal calls of the previous attempt with this
ANSWER_NOW_IT = ("{rn}: la ricerca è chiusa e {rn} non è disponibile. Non chiamare strumenti: rispondi ora alla "
                 "domanda, nel formato richiesto, con le informazioni già recuperate (o di' che non le hai).")
ANSWER_NOW_EN = ("{rn}: the search is closed and {rn} is not available. Do not call any tool: answer the question "
                 "now, in the requested format, with the information already retrieved (or say that you do not have "
                 "it).")
FINAL_ATTEMPTS = 2          # 0.3.6: new final attempts after a final round of internal calls only, never more
# 0.3.39 uncertainty alarm, second review. Two bounds that do NOT depend on the intervention budget (which
# counts successes): how many spans of one round may cost an archive search, and how many spans one journal
# event may describe. An answer that repeats thousands of low-confidence words is a model failure, not a
# reason to repeat the archive and SQL work, nor to write an unbounded event.
UNCERTAIN_MAX_SEARCHES = 8
JOURNAL_SPANS = 32

IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_./\-]{4,}|\d[\d.,:]{2,}")


def internal_call_text(text, names):
    """Recognize only a whole native call for an internal tool; never execute text.

    Quotes, fences, explanations and client tools remain ordinary public text.
    This is a failure classifier, not a second tool parser.
    """
    m = re.fullmatch(r"\s*<tool_call>\s*<function=([^<>\s]+)>"
                     r"(?:(?!</function>|<tool_call>)[\s\S])*</function>\s*</tool_call>\s*", text or "")
    return bool(m and m.group(1) in names)


class ClientGone(Exception):
    """Il client ha chiuso la connessione durante lo stream."""


class Comment(str):
    """emit(Comment(text)): an SSE comment line (`: text`) for the client, like emit(None) but with a reason
    (0.3.7 router mode: `loading model <id>` while the model loads). Clients ignore it."""

    def __new__(cls, text):
        return super().__new__(cls, " ".join(str(text).split()))


class _TwinDeltaOrder:
    """Keep source delta order while the text filter is deciding a possible mark.

    Only an unresolved text suffix delays other fields. Once resolved, original mark spans map the
    filter's output back to its source deltas; seam-escaping backslashes belong to the preceding text.
    The filter alone decides the public text: this queue never reparses a manufactured marker.
    """

    def __init__(self):
        self.filter = twinp.MarkFilter()
        self.pending = []
        self.public = []

    def feed(self, delta):
        self.pending.append(delta)
        self.public.append(self.filter.feed(delta.get("content") or ""))
        return [] if self.filter.pending_len else self._drain()

    def flush(self):
        self.public.append(self.filter.flush())
        return self._drain()

    def _drain(self):
        raw = "".join(d.get("content") or "" for d in self.pending)
        public = "".join(self.public)
        spans = iter(m["span"] for m in twinp.parse_marks(raw))
        span = next(spans, None)
        # Remember each surviving character's original delta, not just the concatenated text.
        owners, chars, pos = [], [], 0
        for index, delta in enumerate(self.pending):
            for char in delta.get("content") or "":
                while span is not None and pos >= span[1]:
                    span = next(spans, None)
                if span is None or pos < span[0]:
                    owners.append(index)
                    chars.append(char)
                pos += 1
        mapped = [[] for _ in self.pending]
        j, previous = 0, 0
        for char, owner in zip(chars, owners):
            # MarkFilter may add an escape at a deletion seam, but never changes other characters.
            while j < len(public) and public[j] != char:
                if public[j] != "\\":
                    raise ValueError("twin text filter lost its source mapping")
                mapped[previous].append(public[j])
                j += 1
            if j >= len(public):
                raise ValueError("twin text filter truncated source text")
            mapped[owner].append(public[j])
            previous, j = owner, j + 1
        if j != len(public):
            raise ValueError("twin text filter added unmapped text")
        out = []
        for delta, text in zip(self.pending, mapped):
            rendered = {k: ("".join(text) if k == "content" else v) for k, v in delta.items()}
            rendered = {k: v for k, v in rendered.items() if v}
            if rendered:
                out.append(rendered)
        self.pending, self.public = [], []
        return out


class Proxy:
    def __init__(self, cfg: Config, upstream: Upstream, store: Store, journal: Journal, counter: TokenCounter,
                 mode: str = "tools"):
        self.cfg, self.up, self.store, self.journal, self.tc = cfg, upstream, store, journal, counter
        self.mode = mode
        self.mgr = Manager(cfg, store, counter, journal)
        self.lock = threading.Lock()
        self.lifecycle = Lifecycle()
        self.autosaver = None
        self.engine = None          # engines.Engine | None (impostato da main; None = Strata)
        self._split_skip_said = False   # issue #90: avviso «il cliente manda già il suo catalogo», una volta
        self._twin_tail = None          # twin protocol v1: the state block of the round being planned
        # 0.3.39 uncertainty alarm: "" = the engine question has not been asked yet, "ask" = the probability
        # fields go in the body, "off" = never (undocumented engine, or the engine refused or ignored them)
        self._probs = ""
        # 0.3.39: said once — a request shape this engine documents as refusing the fields (stream + tools)
        self._probs_shape_said = False
        self._probs_n_said = False
        # 0.3.3: window guard on the innermost Upstream (wrappers - Tracker, ArchivingUpstream - delegate to it)
        self.wguard = WindowGuard(cfg, self.mgr, journal)
        # The optional alarm inserts are shed with the guard's own count, not with the bare estimate: the
        # two differ by the estimate slack, the literal reserve and the image allowance (second review).
        self.mgr.guard_count = lambda msgs, tools: self.wguard.count(msgs, tools, self.mgr.kw)
        base = upstream
        while hasattr(base, "up") and base.__class__.__name__ in ("Tracker", "ArchivingUpstream"):
            base = base.up
        self.base_upstream = base if isinstance(base, Upstream) else None
        if isinstance(base, Upstream):
            base.window_guard = self.wguard
            base.saved_state.bind(journal)

    @managed
    def saved_states(self) -> list:
        base = getattr(self, "base_upstream", None)
        return [base.saved_state] if base is not None else []

    def twin_precheck(self, req: dict, hint=None, twin=None) -> None:
        """Twin boundary validation, before any response header is committed (see Manager.twin_precheck)."""
        self.mgr.twin_precheck(req, hint, twin)

    @managed
    def saved_state_view(self) -> dict:
        return {"suspended": [r for s in self.saved_states() for r in s.view()]}

    @managed
    def saved_state_reset(self, model=None) -> dict:
        if model is not None and not isinstance(model, str):
            raise ValueError("model must be a string")
        with self.lock:                      # not while a request uses the slot
            self.lifecycle.check()
            return {"cleared": [k for s in self.saved_states() for k in s.reset(model)]}

    @managed
    def enable_autosave(self, start: bool = True):
        """Avvolge l'upstream nel Tracker (ripristino automatico) e avvia il thread di autosalvataggio."""
        from .autosave import AutoSaver, Tracker
        if not isinstance(self.up, Tracker):
            self.up = Tracker(self.up, self.store, self.journal, self.cfg)
        self.autosaver = AutoSaver(self)
        if start:
            self.autosaver.start()
        return self.autosaver

    def close(self):
        """Stop admission; close only after quiescence. False leaves stores open.

        Embedders may retry after callers finish; only serve() owns fast process exit.
        """
        return self.lifecycle.close(lambda: [self.store])

    # ------------------------------------------------------------------
    @managed_chat
    def chat(self, req: dict, hint: str | None = None, emit=None, twin: str | None = None) -> tuple[int, dict, dict]:
        """-> (status, corpo risposta non-stream, header extra). Con `emit` (callable(chunk_dict|None)) la risposta
        viene anche trasmessa in streaming chunk per chunk; None = keep-alive.

        twin: value of the X-Mnemonic-Twin request header (twin protocol v1 handshake), honoured only with
        Config.twin_accept_header on; see ctxproxy/twin.py.
        """
        try:
            return self._chat(req, hint, emit, twin)
        finally:
            self._twin_tail = None       # never let one request's state block count in the next

    def _chat(self, req: dict, hint: str | None = None, emit=None, twin: str | None = None):
        router = getattr(self.engine or getattr(self.up, "engine", None), "router_state", None)
        if router is not None:
            # 0.3.7 router mode: model, n_ctx and window are settled before anything is built or sent
            with self.lock:
                self.lifecycle.check()
                select_model(self.up, req.get("model"))
                err = self._router_select(router, req, emit)
                if err is not None:
                    return err
                return self._chat_off(req, emit) if self.mode == "off" \
                    else self._chat_managed(req, hint, emit, twin)
        gw = getattr(self.engine, "ctx_state", None) if self.engine is not None else None
        if gw is not None and self.mode != "off":
            # 0.3.8 Ollama / LM Studio: the real context of the model is read before the prompt is built
            with self.lock:
                self.lifecycle.check()
                select_model(self.up, req.get("model"))
                err = self._router_select(gw, req, emit, event="engine_refused")
                if err is not None:
                    return err
                return self._chat_managed(req, hint, emit, twin)
        if self.mode == "off":
            self.lifecycle.check()
            select_model(self.up, req.get("model"))
            return self._chat_off(req, emit)
        with self.lock:
            self.lifecycle.check()
            select_model(self.up, req.get("model"))
            return self._chat_managed(req, hint, emit, twin)

    def _router_select(self, router, req: dict, emit=None, event: str = "router_refused"):
        from .enginectx import EngineCtxError
        from .router import RouterError
        try:
            if emit is None:
                router.select(req)
            else:
                self._router_select_alive(router, req, emit)
        except (RouterError, EngineCtxError) as e:
            self.journal.log(event, model=req.get("model"), status=e.status, error=e.message[:300])
            return e.status, {"error": {"message": e.message, "type": "router_error" if event == "router_refused"
                                        else "engine_context_error", "code": e.status}}, {}
        return None

    def _router_select_alive(self, router, req: dict, emit):
        """Streaming: select() (which may load the model: 70+ s from a slow disk) runs in a thread while this one
        sends `: loading model <id>` during a real load, or a neutral keep-alive during other slow selection steps,
        every `router_keepalive_s`, so a client with a read timeout does not give up. The window is still settled
        before anything is built. A keep-alive that cannot be written = the client is
        gone: nothing is generated; the thread is joined first (the load itself cannot be stopped and the router
        state must be settled before the lock is released), then ClientGone."""
        from .router import KEEPALIVE_S
        box: dict = {}

        def run():
            try:
                router.select(req)
            except BaseException as e:  # noqa: BLE001
                box["e"] = e
        t0 = time.time()
        t = threading.Thread(target=run, daemon=True, name="router-select")
        t.start()
        every = float(getattr(self.cfg, "router_keepalive_s", KEEPALIVE_S) or KEEPALIVE_S)
        sent, load_sent, model = 0, 0, None
        while True:
            t.join(every)
            if not t.is_alive():
                break
            loading = router.loading
            model = loading or model or req.get("model")
            try:
                if loading:
                    emit(Comment("loading model %s" % model))
                    load_sent += 1
                else:
                    emit(None)
                sent += 1
            except ClientGone:
                waited = round(time.time() - t0, 1)
                t.join()
                self.journal.log("router_client_gone", model=model, waited_s=waited, keepalives=sent,
                                 load_s=round(time.time() - t0, 1), error=str(box.get("e") or "")[:200] or None)
                raise
        if load_sent:
            self.journal.log("router_load_keepalive", model=model, keepalives=load_sent, s=round(time.time() - t0, 1))
        if "e" in box:
            raise box["e"]

    def _chat_off(self, req: dict, emit=None):
        """mode off: plain pass-through (one round, no prompt management)."""
        t0 = time.time()
        try:
            # 0.3.32: `off: True` dice al lettore di stream che questa è la modalità di passaggio diretto:
            # nessuna chiamata trattenuta, nessuna intercettata. Il non-stream era già un passaggio diretto.
            r = self._round(req, emit, {"sent_role": False, "client_calls": 0, "final": False, "off": True}) \
                if emit else self.up.chat(req)
        except UpstreamError as e:
            return e.status, _err_body(e), {}
        self._log_request("off", None, r, t0, 0, 0)
        if emit:
            r.pop("_sent_content", None)
            r.pop("_sent_reasoning", None)
            fin = {k: r.get(k) for k in ("id", "created", "model")}
            emit({**fin, "object": "chat.completion.chunk", "usage": r.get("usage"), "timings": r.get("timings"),
                  "choices": [{"index": 0, "delta": {}, "finish_reason": r["choices"][0].get("finish_reason")}]})
        return 200, r, {}

    def _prepare(self, req, hint, emit, twin=None):
        """prepare() può durare (pacchetto mask + ancora, switch con note): in streaming tiene viva la connessione."""
        if emit is None:
            return self.mgr.prepare(req, upstream=self.up, hint=hint, twin=twin)
        box = {}

        def run():
            try:
                box["p"] = self.mgr.prepare(req, upstream=self.up, hint=hint, twin=twin)
            except BaseException as e:  # noqa: BLE001
                box["e"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        try:
            while t.is_alive():
                t.join(2.0)
                if t.is_alive():
                    emit(None)
        finally:
            # A failed keepalive does not cancel prepare. Settle its shared-state
            # mutations before the caller can release Proxy.chat's request lock.
            t.join()
        if "e" in box:
            raise box["e"]
        return box["p"]

    def _chat_managed(self, req, hint, emit=None, twin=None):
        t0 = time.time()
        rid_req = "q" + uuid.uuid4().hex[:10]
        try:
            p = self._prepare(req, hint, emit, twin)
        except WindowExceeded as e:
            return e.status, _err_body(e), {}
        if hasattr(self.up, "ctx"):
            self.up.ctx = (p.conv, p.seg)
        phys = list(p.messages)
        internal: list[dict] = []
        recalls, recall_logs = [], []
        strip_c, strip_r = [], []
        body = {k: v for k, v in req.items() if k not in ("messages", "tools", "stream", "stream_options")}
        if p.twin and p.kw_tools is not None:
            # The client overrode the rendered catalog: send the one the schema policy passed, not the raw one.
            ctk = body.get("chat_template_kwargs")
            body = {**body, "chat_template_kwargs": {**(ctk if isinstance(ctk, dict) else {}),
                                                     "tools": p.kw_tools}}
        if p.response_limit is not None:
            body = set_mt(body, p.response_limit)
        resp = marks_response = None
        msgs_c = req.get("messages") or []
        last_user = max((i for i, m in enumerate(msgs_c) if is_human_user(m)), default=None)
        lu_text = content_text(msgs_c[last_user].get("content"))[:300] if last_user is not None else ""
        lu_full = content_text(msgs_c[last_user].get("content")) if last_user is not None else ""
        if self.cfg.recall_leaf_select:
            # selettore a sotto-blocco foglia: guida = ultima domanda dell'utente (intera), dichiarata nell'estratto
            self.mgr.question = content_text(msgs_c[last_user].get("content")) if last_user is not None else ""
        stream_state = {"sent_role": False, "client_calls": 0} if emit else None
        if stream_state is not None and p.twin and self.cfg.twin_strip_marks:
            # twin_strip_marks: the model's marks must not reach the client, not even split across two SSE
            # chunks (twin.MarkFilter holds back any possible beginning of a marker).
            stream_state["twin_strip"] = True
        # 0.3.39 uncertainty alarm: the streaming flags are NOT set here. They are derived inside the loop,
        # after each physical round is planned, from the body really sent (`_uncertain_stream_state`).
        # 0.3.39 uncertainty alarm, per turn: interventions already made, blocks already injected, and the
        # chain filter of the search (the same max_idx the explicit recall uses)
        st_u = {"done": 0, "rids": set(), "max_idx": last_user, "redos": 0}
        guard_on = bool(getattr(self.cfg, "window_guard", True))
        # Twin protocol v1, third review: trust at the physical boundary belongs to a tag on the messages the
        # proxy ITSELF rendered (recall results, loaded definitions, constant notices), never to role "tool".
        # The window's receipts quote the model's own call arguments and must be encoded like any raw text.
        rendered = (lambda m: {**m, TWIN_RENDERED: True}) if p.twin else (lambda m: m)
        twin_state = None
        phys0 = list(phys)          # P0: prompt prepared before the loop (masking, segments)
        if p.twin:
            # The protocol's own tail is rebuilt at every round, so it is NOT part of the fixed prefix.
            # It is tagged, so the post-recall behaviors keep reading the logical end of the conversation
            # (answerfix.logical) and window.clean() removes the tag before the body is sent.
            twin_state = {**p.messages[-1], TWIN_STATE: True}
            phys0 = [m for m in phys0 if m is not p.messages[-1]]
        loop: list[dict] = []       # what the loop adds (calls, reasoning, results): removable, see window.py
        floor = self._answer_floor(body)
        final = False
        tries = made = 0            # 0.3.5/0.3.6: new final attempts tried / made (at most FINAL_ATTEMPTS)
        no_think = False            # 0.3.6: the last attempt goes with the reasoning off (T not applied)
        st = SearchState()
        self._twin_tail = twin_state     # counted by _wcount for every decision of this request
        if guard_on:
            self._check_floor(p, phys0, body, floor, st)
        rnd = -1
        redo_same = False           # the interrupted round runs again under its OWN number (see below)
        for _step in range(self.cfg.max_recall_rounds + 4):
            if redo_same:
                # 0.3.39, second review: a round made again after an incomplete generation is the SAME
                # logical round. Advancing the counter declared the retry final and took the recall tool
                # away from a round that never finished generating; only the separate redo allowance of
                # `st_u["redos"]` pays for it.
                redo_same = False
            else:
                rnd += 1
            if rnd > self.cfg.max_recall_rounds + 2:
                break
            tools_r = p.tools
            if twin_state is not None:
                # Size the outbound tail BEFORE planning: masking, recall trimming and the output clamp
                # must all decide on the prompt that is really sent, tail included (functional HIGH 4).
                twin_state = self._twin_tail = self._twin_tail_for(p, phys0, loop, guard_on, internal,
                                                                   msgs_c, twin_state)
            if guard_on:
                final, tools_r = self._plan_round(p, phys0, loop, body, rnd, floor, lu_full, st)
                phys = phys0 + clean(loop)
            synth: set = set()
            if twin_state is not None:
                # Keep internal events raw for persistence; encode them once at the physical boundary.
                phys = list(phys0)
                raw_loop = list(loop if guard_on else internal)
                cooked = clean([self.mgr._twin_safe_internal(x) for x in raw_loop], twin=True)
                # which of these the PROXY authored: `drop_thinking` must not read the alarm's own
                # evidence insert as the client's last question (functional HIGH 10)
                synth = {id(c) for c, x in zip(cooked, raw_loop) if x.get(TWIN_ALARM)}
                phys.extend(cooked)
            # issue #90: schemi dei soli strumenti già caricati nel prompt fisico di QUESTO giro
            tools_r = self.mgr.promote_tools(tools_r, p.catalog, phys,
                                             split=getattr(p, "grammar_tools", None) is not None)
            if twin_state is not None:
                # State follows every physical recall round and counts THIS round without itself.
                start = self.mgr._segment_for(p.conv, p.hs)[1]
                self._twin_tail = None
                estimate = self.mgr.estimate(phys, tools_r)[0]
                twin_state = {"role": "user", TWIN_STATE: True, "content": self.mgr.twin_state(
                    p.conv, msgs_c, p.hs, start, estimate)}
                self._twin_tail = twin_state
                phys.append(twin_state)
            # modo separazione: `tools_r` resta la lista RESA (prompt, conteggi), la grammatica va a parte
            body_r = self._send_body(p, body, self._round_grammar(p, phys, final), tools_r, bool(emit))
            if twin_state is not None and template_kwargs(body_r).get("preserve_thinking") is False:
                # The proxy's own tail would be read by the engine's template as the last user turn, and the
                # reasoning of the tool turn in progress would be thrown away. The proxy removes exactly what
                # the client asked to remove and tells the engine to preserve the rest (functional HIGH 5).
                phys = drop_thinking(phys, synthetic=synth)
                ctk = body_r.get("chat_template_kwargs")
                body_r = {**body_r, "chat_template_kwargs": {**(ctk if isinstance(ctk, dict) else {}),
                                                             "preserve_thinking": True}}
            self._live(p, phys, rnd, body)
            if stream_state is not None:
                # 0.3.39, third review (functional HIGH 1): the alarm's collection flags are derived HERE,
                # after this round has been planned and `body_r` is the body really going out. The
                # REMAINING intervention count goes with them: re-reading the configured maximum re-armed
                # the hold and the abort on a round that could no longer be replaced (fourth review, R1).
                self._uncertain_stream_state(p, stream_state, body, body_r,
                                             left=int(self.cfg.twin_uncertain_max_recalls or 0)
                                             - st_u["done"])
                stream_state["internal"] = self._internal_names(p, phys)
                stream_state["final"] = final
                stream_state["twin_last"] = self._last_round(rnd)
            self.wguard.where = "final" if final else ("answer" if rnd == 0 else "recall_round")
            try:
                resp = self._run_round(p, body_r, phys, rnd, tools_r, no_think, emit, stream_state)
                asked = self._uncertain_asked(body_r)
            except UpstreamError as e:
                retry = self._uncertain_fallback(p, e, body_r, rnd, self._uncertain_mymove(p, body))
                if retry is None:
                    self.journal.log("upstream_error", conv=p.conv, status=e.status, error=str(e)[:300])
                    return e.status, _err_body(e), {}
                try:
                    resp = self._run_round(p, retry, phys, rnd, tools_r, no_think, emit, stream_state)
                except UpstreamError as e2:
                    self._uncertain_retry_failed(p, rnd, e2, first=e)
                    self.journal.log("upstream_error", conv=p.conv, status=e2.status, error=str(e2)[:300])
                    return e2.status, _err_body(e2), {}
                except BaseException as e3:
                    # 0.3.39, third review (functional HIGH 4): the pending decision is local to THIS
                    # attempt. A retry that dies in any other way (a reset, an invalid body, a client that
                    # hangs up) is no evidence about the field, and leaving `_probs` on "retry" silently
                    # stopped every later request from probing. The event records the failure that really
                    # happened, not the original refusal (fourth review, C9).
                    self._uncertain_retry_failed(p, rnd, e3, reason="retry_error", first=e)
                    raise
                self._uncertain_refused(p, rnd, e, resp)
                asked = False
            except ClientGone:
                self.journal.log("client_disconnect", conv=p.conv, round=rnd, req=rid_req,
                                 ms=round((time.time() - t0) * 1000))
                raise
            finally:
                self.wguard.where = ""
            self._log_request("managed", p, resp, t0, rnd, len(phys))
            self._live(p, phys, rnd, body, resp)
            msg = resp["choices"][0]["message"]
            calls = msg.get("tool_calls") or []
            internal_names = self._internal_names(p, phys)
            blocked = [c for c in calls if self.cfg.receipt_guard and receipt_contaminated(
                (c.get("function") or {}).get("name"), (c.get("function") or {}).get("arguments"))]
            mine = [c for c in calls if (c.get("function") or {}).get("name") in internal_names or c in blocked]
            # 0.3.39 uncertainty alarm, decided on the answer this round produced and BEFORE anything of it
            # is published: either the round is run again (a recall went in, or an incomplete generation has
            # to be made whole), or whatever was held back for that decision is released now.
            again, inj = self._uncertain_gate(p, resp, body, phys, rnd, st_u, emit, stream_state,
                                              calls, bool(mine), final, asked, tools_r, synth)

            if again == "recall":
                # Where the message goes depends on the window guard: with the guard on the round's own
                # messages live in `loop` and the physical prompt is rebuilt from it; with the guard off
                # the loop appends straight to `phys` and to the internal copy.
                if guard_on:
                    loop.append(inj)
                    phys = phys0 + clean(loop)
                else:
                    phys = phys + [inj]
                    internal.append(inj)
                continue
            if again == "redo":
                redo_same = True
                continue
            if again == "failed":
                return 502, {"error": {"message": "upstream stream ended without a terminal choice",
                                       "type": "upstream_error"}}, {}
            if not mine:
                self._publish_held(emit, stream_state, resp)
                break
            others = [c for c in calls if c not in mine]
            if p.twin:
                # A mixed reply is returned to the client: its marks must have the same identity as the
                # subsequent history scan. Only responses consumed entirely by the proxy are internal.
                events = self.mgr.twin_response_marks(
                    p.conv, msgs_c, p.hs, content_text(msg.get("content")), ordinal=0 if others else rnd + 1)
                p.events.extend(events)
                if any(e.get("event") == "twin_mark" for e in events):
                    # An intermediate drop/failed changes what must be hidden: the FIXED prefix has to be
                    # rebuilt, or the next prompt keeps the whole result while its tail declares it hidden
                    # and the index contradicts the inline marker (third review, functional HIGH 3).
                    phys0 = self._twin_rebuild_prefix(p, phys0)
                marks_response = resp
            deliver = None            # #90: turno misto servito senza rilanciare il modello (vedi sotto)
            if guard_on and final and not others and tries < FINAL_ATTEMPTS \
                    and not (msg.get("content") or "").strip():
                # 0.3.5: the final round (no internal tools offered) returned ONLY internal calls - the model saw
                # recall used earlier and called it anyway. Instead of an empty answer: a new final attempt, with
                # the calls answered by the closing notice (nothing searched), if it fits with F.
                # 0.3.6: if that attempt too returns only internal calls, a LAST one with the reasoning off and the
                # explicit instruction to answer now in the requested format (Flash Next at 64K reasoned up to the
                # budget and called recall again: AgentLongBench confirmation run). Never more than two. When attempt
                # 1 does not fit, attempt 2 is tried at once (it can go without the calls: see _final_retry).
                ok = False
                while tries < FINAL_ATTEMPTS and not ok:
                    tries += 1
                    nbody = self._no_think_body(body) if tries == FINAL_ATTEMPTS else body
                    ok = self._final_retry(p, phys0, loop, nbody, rnd, floor, lu_full, st, msg, mine, tools_r,
                                           attempt=tries, ref_body=body)
                if ok:
                    made += 1
                    if tries == FINAL_ATTEMPTS:
                        body, no_think = nbody, True
                    if emit:
                        if tries == FINAL_ATTEMPTS:
                            info = ("\n[gestore del contesto: ricerca chiusa, %s non eseguita; ultimo tentativo di "
                                    "risposta, senza ragionamento]\n" if p.lang == "it" else
                                    "\n[context manager: search closed, %s not run; last answer attempt, reasoning "
                                    "off]\n") % p.recall_name
                        else:
                            info = ("\n[gestore del contesto: ricerca chiusa, %s non eseguita; nuovo tentativo di "
                                    "risposta]\n" if p.lang == "it" else
                                    "\n[context manager: search closed, %s not run; new answer attempt]\n") \
                                % p.recall_name
                        self._emit_delta(emit, stream_state, resp, {"reasoning_content": info})
                        strip_c.append(resp.get("_sent_content", ""))
                        strip_r.append(resp.get("_sent_reasoning", "") + info)
                    phys = phys0 + clean(loop)
                    continue
            if others or rnd > self.cfg.max_recall_rounds or final:
                # chiamate miste (o troppi giri, o giro finale per spazio).
                # fix #90: in un turno misto le chiamate di PAGINAZIONE (caricatore `tools` e chiamata a uno
                # strumento del catalogo non ancora caricato) non si scartano: sono letture di definizioni, senza
                # effetti collaterali. Si eseguono qui, al client vanno solo le sue chiamate e il modello NON
                # viene rilanciato in questo turno (riemetterebbe azioni che il client ha già ricevuto): trova le
                # definizioni al turno dopo, reinserite con gli altri eventi interni. Fuori dai giri interni
                # disponibili (tetto giri, giro finale per spazio) resta lo scarto di prima.
                load = [c for c in mine if c not in blocked
                        and (c.get("function") or {}).get("name") not in p.recall_aliases] \
                    if others and not (rnd > self.cfg.max_recall_rounds or final) else []
                # 0.3.32: in un turno misto le chiamate BLOCCATE dalla guardia non svaniscono più. Restano nel
                # gruppo interno: il modello riceve `guard_msg` al TURNO SUCCESSIVO (reinserito con gli altri
                # eventi interni), senza essere rilanciato adesso e senza che il client veda la chiamata. Per
                # loro il tetto dei giri e il giro finale non hanno ragione d'essere — non c'è nessun rilancio
                # da limitare — e lo spazio lo controlla `_fit_other` più sotto.
                guarded = [c for c in mine if c in blocked] if others else []
                if not load and not guarded:
                    # la recall non eseguita sparisce (invariato: vedi test_mixed_calls_*)
                    msg["tool_calls"] = others or None
                    if not others:
                        msg.pop("tool_calls", None)
                        resp["choices"][0]["finish_reason"] = "stop"
                    self.journal.log("recall_dropped", conv=p.conv, count=len(mine), mixed=bool(others), round=rnd,
                                     names=sorted({(c.get("function") or {}).get("name") for c in mine}),
                                     final=final, retry=made > 0, retry_no_room=tries > made, attempts=made,
                                     thinking_off=no_think)
                    break
                deliver = others
                rest = [c for c in mine if c not in load and c not in guarded]
                if rest:
                    # recall non eseguita nello stesso turno misto: scartata come prima
                    self.journal.log("recall_dropped", conv=p.conv, count=len(rest), mixed=True,
                                     round=rnd, names=sorted({(c.get("function") or {}).get("name")
                                                              for c in rest}),
                                     final=final, retry=made > 0, retry_no_room=tries > made, attempts=made,
                                     thinking_off=no_think)
                mine = [c for c in mine if c in load or c in guarded]
                n_strip = len(strip_c)
            # ciclo tool lato server: assistant(recall) + risultati, poi di nuovo a Strata
            amsg = {"role": "assistant", "content": "" if deliver is not None else (msg.get("content") or ""),
                    "tool_calls": mine}
            if msg.get("reasoning_content") and deliver is None:
                amsg["reasoning_content"] = msg["reasoning_content"]
            new = [amsg]
            if emit:
                # ciò che il client ha già visto di questo giro: verrà tolto dal suo messaggio al turno dopo
                strip_c.append(resp.get("_sent_content", ""))
                strip_r.append(resp.get("_sent_reasoning", ""))
            if guard_on and not final:
                # S of INV-3 (0.3.5): complete generation of this internal round, measured before any clean-up
                st.saw_generation((resp.get("usage") or {}).get("completion_tokens"),
                                  resp["choices"][0].get("finish_reason") or "")
            done = []                    # calls that got a result (the assistant message keeps only these)
            # Only batches with distinct explicit ids share a budget. Once active, include other recall
            # results too: an interleaved query must not consume a later id's share. Single-id and query-only
            # rounds retain the 0.3.13 path, including its byte-for-byte result rendering.
            batch_calls = []
            ids = set()
            for call in mine:
                if call in blocked or (call.get("function") or {}).get("name") not in p.recall_aliases:
                    continue
                batch_calls.append(call)
                args = (call.get("function") or {}).get("arguments")
                try:
                    args = json.loads(args) if isinstance(args, str) else args
                except (ValueError, TypeError):
                    continue
                if isinstance(args, dict) and isinstance(args.get("id"), str) and args["id"]:
                    ids.add(args["id"])
            batch_left = len(batch_calls) if guard_on and len(ids) > 1 else 0
            for c in mine:
                ts = time.time()
                a = (c.get("function") or {}).get("arguments")
                cname = (c.get("function") or {}).get("name")
                meta: list = []
                if guard_on and st.force_final:
                    # 0.3.5: the search is closed (no room): the other calls of this round do not search; they leave
                    # the assistant message so the tool protocol stays coherent
                    self.journal.log("recall_skipped", conv=p.conv, round=rnd, name=cname, args=str(a)[:300],
                                     reason=st.reason)
                    if c in blocked:
                        # la guardia ha bloccato la chiamata ma il messaggio NON è stato consegnato al modello
                        self.journal.log("receipt_guard", conv=p.conv, round=rnd, name=cname, args=str(a)[:500],
                                         delivered=False, reason="search_closed")
                    continue
                if c in blocked:
                    out = guard_msg(p.lang).replace("{rn}", p.recall_name)
                    if guard_on:
                        out = self._fit_other(p, phys0, loop, new, body, rnd, floor, lu_full, out, st)
                        if out is None:
                            self.journal.log("receipt_guard", conv=p.conv, round=rnd, name=cname,
                                             args=str(a)[:500], delivered=False, reason="no_room")
                            continue
                    new.append(rendered({"role": "tool", "tool_call_id": c.get("id"), "content": out}))
                    done.append(c)
                    self.journal.log("receipt_guard", conv=p.conv, round=rnd, name=cname, args=str(a)[:500],
                                     delivered=True)
                    if emit:
                        info = ("\n[gestore del contesto: chiamata %s bloccata (copia di una ricevuta)]\n"
                                if p.lang == "it" else
                                "\n[context manager: call %s blocked (copy of a receipt)]\n") % cname
                        self._emit_delta(emit, stream_state, resp, {"reasoning_content": info})
                        strip_r[-1] += info
                    continue
                if cname not in p.recall_aliases:
                    out = self._tools_call(p, phys + new, cname, a, rnd)
                    if guard_on:
                        out = self._fit_other(p, phys0, loop, new, body, rnd, floor, lu_full, out, st)
                        if out is None:
                            continue
                    new.append(rendered({"role": "tool", "tool_call_id": c.get("id"), "content": out}))
                    done.append(c)
                    if emit:
                        info = ("\n[%s: definizioni caricate]\n" if p.lang == "it" else
                                "\n[%s: definitions loaded]\n") % cname
                        self._emit_delta(emit, stream_state, resp, {"reasoning_content": info})
                        strip_r[-1] += info
                    continue
                src = None
                note = None
                if rnd >= self.cfg.max_recall_rounds:
                    # ultimo giro: niente nuova ricerca, il modello deve rispondere con ciò che ha (G3). With the guard
                    # on this round is already final (0.3.5): only the guard-off path gets here.
                    out = (LIMIT_MSG if p.lang == "it" else LIMIT_MSG_EN).replace("{rn}", p.recall_name)
                elif guard_on:
                    limit = None
                    if batch_left and c in batch_calls:
                        limit = self._batch_result_cap(p, phys0, loop, new, body, rnd, floor, lu_full,
                                                       st, batch_left)
                        batch_left -= 1
                    out = self.mgr.recall(p.conv, a, max_idx=last_user, meta=meta,
                                          max_tokens=self.cfg.recall_max_tokens if limit is None else limit)
                    got = self._fit_result(p, phys0, loop, new, body, rnd, floor, lu_full, a, out, meta,
                                           last_user, st, result_limit=limit)
                    if got is None:
                        continue                  # not even the "no room" notice fits: the call leaves the group
                    out, src, note = got
                else:
                    out = self.mgr.recall(p.conv, a, max_idx=last_user, meta=meta)
                    # ricontrollo del budget: il risultato non deve far uscire il prompt dalla finestra
                    resp_budget = int(body.get("max_tokens") or self.cfg.default_response)
                    room = self.cfg.window - self.cfg.reserve - resp_budget \
                        - self.mgr.estimate(phys + new, p.tools)[0] - 64
                    need = self.tc.count(out)
                    if need > max(room, 0):
                        # 0.3.0 (t_5de89914): a finestra piccola prima si accorcia lo spazio della risposta (fino a
                        # default_response), poi si taglia il risultato. Prima il risultato veniva tagliato a zero.
                        floor = min(resp_budget, int(self.cfg.default_response))
                        give = min(need - max(room, 0), resp_budget - floor) if room + resp_budget - floor > 0 else 0
                        if give > 0:
                            body["max_tokens"] = resp_budget - give
                            room += give
                            self.journal.log("response_shrunk", conv=p.conv, round=rnd, max_tokens=resp_budget - give,
                                             was=resp_budget)
                    if need > max(room, 0) and self.cfg.recall_leaf_select:
                        # selettore foglia: si rifà la scelta dentro lo spazio rimasto (cornice e coda comprese),
                        # togliendo i blocchi meno pertinenti invece di tagliare il testo a metà
                        meta.clear()
                        out = self.mgr.recall(p.conv, a, max_idx=last_user, meta=meta, max_tokens=max(room, 0))
                        need = self.tc.count(out)
                    if need > max(room, 0):
                        out = self.mgr.fit_tokens(out, max(room, 0), exact=self.cfg.recall_leaf_select)
                        self.journal.log("recall_trimmed", conv=p.conv, room=room, round=rnd)
                tmsg = rendered({"role": "tool", "tool_call_id": c.get("id"), "content": out})
                if guard_on:
                    tmsg["_src"] = src or []
                    if note:
                        tmsg["_final_note"] = note
                new.append(tmsg)
                done.append(c)
                rec = self.journal.log("recall", conv=p.conv, req=rid_req, round=rnd, last_user=lu_text,
                                       args=a, results=meta, chars=len(out), tokens=self.tc.count(out),
                                       ms=round((time.time() - ts) * 1000, 2))
                recalls.append({k: rec[k] for k in ("args", "tokens")})
                recall_logs.append((rec, out))
                if emit:
                    # #88: la lingua della conversazione, come per gli altri segnaposti di questo giro
                    info = ("\n[%s %s: %d risultati]\n" if p.lang == "it" else
                            "\n[%s %s: %d results]\n") % (cname, _short(a), len(meta))
                    self._emit_delta(emit, stream_state, resp, {"reasoning_content": info})
                    strip_r[-1] += info
            if guard_on and len(done) < len(mine):
                # 0.3.5: calls without a result leave the assistant message (tool protocol coherent); a group left
                # without any result is cancelled as a whole (the round's cost, never older evidence)
                if done:
                    new[0] = {**new[0], "tool_calls": done}
                else:
                    self.journal.log("recall_group_cancelled", conv=p.conv, round=rnd, calls=len(mine),
                                     reason=st.reason)
                    new = []
                self.journal.log("recall_dropped", conv=p.conv, count=len(mine) - len(done), mixed=False,
                                 round=rnd, names=sorted({(c.get("function") or {}).get("name") for c in mine
                                                          if c not in done}), final=True, reason=st.reason)
            if guard_on:
                loop += new
                phys = phys0 + clean(loop)
            else:
                phys += new
                internal += new
            if deliver is not None:
                # fix #90: al client solo le sue chiamate, intatte; testo e ragionamento di questo giro restano
                # suoi (non ne teniamo copia interna, quindi niente strip: altrimenti andrebbero persi).
                msg["tool_calls"] = deliver
                del strip_c[n_strip:]
                del strip_r[n_strip:]
                break
        # Only the surviving response is published. A discarded recall can end the loop without another
        # generation; its text is then final, unlike a round whose internal call actually regenerates.
        self._publish_held(emit, stream_state, resp)
        if guard_on:
            internal = clean(loop)
        # controllo post-risposta (K) e pulizia del ragionamento di T/K (answerfix.py)
        resp = answerfix.guard(self, p, body, phys, resp, emit, tools=tools_r if guard_on else "_p")
        answerfix.finish(self, p, resp)
        # Never promote private reasoning or guess an answer when a closed search ends without public text.
        msg = resp["choices"][0]["message"]
        raw_internal = final and internal_call_text(content_text(msg.get("content")), self._internal_names(p, phys))
        missing_answer = final and not msg.get("tool_calls") and (
            not content_text(msg.get("content")).strip() or raw_internal)
        if missing_answer:
            notice = ("[gestore del contesto: ricerca chiusa; il modello non ha prodotto una risposta finale "
                      "testuale. Nessuna risposta è stata dedotta dal ragionamento privato.]" if p.lang == "it" else
                      "[context manager: search closed; the model did not produce a final text answer. "
                      "No answer was inferred from private reasoning.]")
            msg["content"] = notice
            self.journal.log("final_answer_missing", conv=p.conv, round=rnd, attempts=made,
                             thinking_off=no_think, reason="internal_call_as_text" if raw_internal else "no_public_text")
            if emit:
                self._emit_delta(emit, stream_state, resp, {"content": notice})
        if internal and p.hs:
            self.mgr.remember_internal(p.conv, p.hs[-1], internal, "".join(strip_c), "".join(strip_r))
        # Twin protocol v1: the marks of the answer just produced are applied NOW, at the index the message
        # will occupy in the client's history, so they work even when twin_strip_marks removes them from the
        # copy the client gets back. Idempotent: the next request's history scan finds them already applied.
        if p.twin:
            answer = content_text(msg.get("content"))
            if resp is not marks_response:
                p.events.extend(self.mgr.twin_response_marks(p.conv, msgs_c, p.hs, answer))
            if self.cfg.twin_strip_marks and answer:
                msg["content"] = twinp.strip_marks(answer)
        if recall_logs:
            self._recall_use(p.conv, rid_req, recall_logs, resp["choices"][0]["message"])
        st = self.store.stats(p.conv)
        u = resp.get("usage") or {}
        ctx = {"conversation_id": p.conv, "mode": self.mode, "segment": p.seg,
               "active_tokens": u.get("prompt_tokens"), "active_tokens_est": p.est_tokens,
               "virtual_tokens": p.virtual_tokens, "masked": p.masked, "masked_tokens": p.masked_tokens,
               "masked_saved": p.masked_saved,
               "archived": st["archived"], "recalls": recalls,
               "final_answer_missing": bool(missing_answer),
               "cached_tokens": (u.get("prompt_tokens_details") or {}).get("cached_tokens"),
               "prompt_read": (resp.get("timings") or {}).get("prompt_n"),
               "invalidated_suffix_tokens": (p.invalidated or {}).get("tokens", 0),
               "invalidated_cause": (p.invalidated or {}).get("cause"),
               "auto_recall": next(({"injected": e.get("injected"), "tokens": e.get("tokens"),
                                     "ids": [x["rid"] for x in e.get("pieces") or []]}
                                    for e in p.events if e.get("event") == "auto_recall"), None),
               "events": [e["event"] for e in p.events]}
        resp["strata_context"] = ctx
        for k in ("_sent_content", "_sent_reasoning"):
            resp.pop(k, None)
        if self._uncertain_mode(p):
            # Only the alarm's own round metadata is private. With the alarm off these names belong to
            # whoever runs the engine: a vendor extension of the response travels on as it did before.
            for k in ("_twin_probs", "_twin_prob_metadata", "_twin_held", "_twin_aborted"):
                resp.pop(k, None)
        hdr = {"X-Strata-Context": "seg=%d active=%s virtual=%d masked=%d recalls=%d cached=%s" % (
            p.seg, u.get("prompt_tokens"), p.virtual_tokens, p.masked, len(recalls), ctx["cached_tokens"])}
        if emit:
            fin = {"id": resp.get("id"), "object": "chat.completion.chunk", "created": resp.get("created"),
                   "model": resp.get("model"),
                   "choices": [{"index": 0, "delta": {}, "finish_reason": resp["choices"][0].get("finish_reason")}],
                   "usage": resp.get("usage"), "strata_context": ctx}
            if resp.get("timings"):
                fin["timings"] = resp["timings"]
            emit(fin)
        return 200, resp, hdr

    # ---------- 0.3.3 window guard: recall loop (window.py) ----------
    def _answer_floor(self, body) -> int:
        """F: answer tokens the client call always gets: the client's max_tokens (or default_response), lowered to
        response_floor when that is set, never more than a quarter of the window."""
        mt = int(body.get("max_completion_tokens") or body.get("max_tokens") or self.cfg.default_response)
        rf = int(self.cfg.response_floor or 0)
        f = min(mt, rf) if rf > 0 else mt
        return max(1, min(f, max(1, int(self.cfg.window) // 4)))

    def _final_tools(self, p, phys):
        """Final call for lack of space: the client's tools only (the proxy's own are not offered).
        Issue #90: gli strumenti del catalogo già caricati sono strumenti DEL CLIENT, quindi restano offerti
        (con il modo di compatibilità acceso anche con il loro schema completo).

        Modo separazione: la lista RESA nel prompt NON cambia al giro finale (è il senso della correzione: il
        prefisso cacheato resta valido). La revoca degli strumenti interni vive nell'array di grammatica
        (`_round_grammar`), dove conta davvero: il modello non può più chiamarli."""
        if getattr(p, "grammar_tools", None) is not None:
            return p.tools
        if not getattr(self.cfg, "final_drop_internal_tools", True) or not p.tools:
            return self.mgr.promote_tools(p.tools, p.catalog, phys)
        names = self._internal_names(p, phys)
        out = [t for t in p.tools if ((t or {}).get("function") or {}).get("name") not in names]
        out = self.mgr.promote_tools(out, p.catalog, phys)
        return out or None

    def _twin_rebuild_prefix(self, p, phys0):
        """Rebuild the fixed prefix with the marks accepted so far in THIS request.

        The loop keeps its initial prefix and regenerates only the tail, so a ``drop`` accepted in an
        internal reply left all the tokens of the result in the next prompt while the tail declared it
        hidden, and a ``failed`` gave one provenance inline and another in the index of the same prompt
        (third review, functional HIGH 3).
        """
        args = getattr(p, "build_args", None)
        if not args:
            return phys0
        msgs, hs, start, notes_msg, pins_msg = args
        try:
            phys, _origin = self.mgr.build(msgs, hs, start, notes_msg, pins_msg, twin_state="")
        except Exception as e:  # noqa: BLE001  the current prefix is a valid prompt
            self.journal.log("twin_prefix_rebuild", conv=p.conv, used=False, error=repr(e)[:200])
            return phys0
        self.journal.log("twin_prefix_rebuild", conv=p.conv, used=True, messages=len(phys))
        return phys

    def _twin_tail_for(self, p, phys0, loop, guard_on, internal, msgs_c, previous):
        """The state block as it will be sent at THIS round, sized before any planning decision.

        The occupancy figure still counts the prompt without the block itself (its own size would not be
        stable), but the block's SIZE is now known to the planner (third review, functional HIGH 4).
        """
        phys = list(phys0)
        phys.extend(clean([self.mgr._twin_safe_internal(x) for x in (loop if guard_on else internal)], twin=True))
        tools = self.mgr.promote_tools(p.tools, p.catalog, phys,
                                       split=getattr(p, "grammar_tools", None) is not None)
        saved, self._twin_tail = getattr(self, "_twin_tail", None), None
        try:
            estimate = self.mgr.estimate(phys, tools)[0]
            start = self.mgr._segment_for(p.conv, p.hs)[1]
            text = self.mgr.twin_state(p.conv, msgs_c, p.hs, start, estimate)
        except Exception:  # noqa: BLE001  the previous block is a valid prompt; a guard failure is not fatal
            self._twin_tail = saved
            return previous
        return {"role": "user", TWIN_STATE: True, "content": text}

    def _wcount(self, phys, tools, body) -> int:
        """Token count of a physical prompt. The twin protocol's own tail counts too.

        Planning, masking, recall trimming and the output clamp all go through here: without the tail they
        decided on a prompt that was never sent, refused a 2,621-token window while 2,620 succeeded, and
        declared a request fitting that the final guard then rejected (third review, functional HIGH 4).

        The catalog is NOT resolved here. This function is on the released path (planning, masking, the
        output clamp) with the protocol off too, and changing how it prices a client's rendered override
        would change the released product under the guise of an optional protocol. The alarm resolves the
        catalog itself, where it needs to (`_uncertain_catalog`).
        """
        tail = getattr(self, "_twin_tail", None)
        if tail is not None and not any(m is tail for m in phys):
            phys = list(phys) + [tail]
        return self.wguard.count(phys, tools, template_kwargs(body))

    @staticmethod
    def _uncertain_catalog(body, tools):
        """The catalog the engine will RENDER for this body: the alarm's own resolution.

        ``chat_template_kwargs.tools`` takes precedence over the top-level array (llama.cpp
        common/chat.cpp, and `WindowGuard.count_body` resolves it the same way on the way out). Pricing
        the top-level array instead counted a prompt that would never be built, so the admission check
        could accept an injection the next physical request cannot carry (third review, HIGH 2). Only the
        alarm asks this: the released counting path is untouched.
        """
        ctk = (body or {}).get("chat_template_kwargs")
        if isinstance(ctk, dict) and "tools" in ctk:
            return ctk.get("tools") or None
        return tools

    def _round_grammar(self, p, phys, final: bool):
        """Issue #90, modo separazione: l'array `tools` del giro, cioè SOLO grammatica e parser delle chiamate =
        catalogo reso + schemi completi degli strumenti già caricati nel prompt fisico di questo giro, meno gli
        strumenti interni quando il giro è finale. None = separazione non attiva (nessun campo nuovo nel corpo).

        La lista resa (il prompt) non entra qui: è `p.tools`, identica in tutti i giri."""
        if getattr(p, "grammar_tools", None) is None:
            return None
        base = p.tools
        if final and getattr(self.cfg, "final_drop_internal_tools", True) and p.tools:
            names = self._internal_names(p, phys)
            base = [t for t in p.tools if ((t or {}).get("function") or {}).get("name") not in names]
        return self.mgr.grammar_tools(base, p.catalog, phys)

    def _send_body(self, p, body, grammar, tools=None, stream: bool = False) -> dict:
        """Corpo del giro con l'array di grammatica agganciato (campo privato, rimosso da Upstream prima
        dell'invio). Se il CLIENTE manda già `chat_template_kwargs.tools`, il suo catalogo non si sovrascrive:
        la separazione salta per questa richiesta, e lo dice."""
        ctk = body.get("chat_template_kwargs")
        client_kw = isinstance(ctk, dict) and "tools" in ctk
        # llama.cpp refuses `logprobs` when `stream` is true and the TOP-LEVEL tools array is not empty.
        # With native splitting that array is the GRAMMAR array, not the rendered catalog, and the final
        # round's grammar array can be empty while the rendered list still names `recall`: testing the
        # rendered list made the wire request eligible and sent it with no probe, so the alarm could never
        # act on a supported combination of options (fourth review, P1).
        top = grammar if (grammar is not None and not client_kw) else tools
        body = self._uncertain_body(p, body, top, stream)
        if grammar is None:
            return body
        if client_kw:
            if not self._split_skip_said:
                self._split_skip_said = True
                self.journal.log("native_split_skip", conv=p.conv, reason="client_kwargs_tools",
                                 note="the client sends its own chat_template_kwargs.tools: not overwritten, "
                                      "schemas not promoted")
            return body
        return {**body, GRAMMAR_KEY: grammar}

    # ---------- 0.3.39 uncertainty alarm (uncertain.py, docs/twin-protocol.md) ----------
    def _uncertain_mode(self, p) -> str:
        """The alarm's mode for THIS request: ``""`` (off), ``"observe"`` or ``"act"``.

        Off unless the conversation speaks the twin protocol: the alarm asks the engine for something extra
        and may add a message to the prompt, and neither may happen to a conversation that did not opt in.
        """
        if not getattr(p, "twin", ""):
            return ""
        if self._probs == "off":
            return ""
        return uncertain.normalize_mode(getattr(self.cfg, "twin_uncertain", ""))

    def _uncertain_asking(self, p) -> bool:
        """True when this request may carry ``logprobs``/``top_logprobs``. Asks the engine question ONCE.

        The question is not "does this engine support it" (no endpoint says so) but "is this an engine whose
        documentation defines the fields": on any other engine an unknown field could be refused and a
        working turn must not be risked on a guess. ``twin_uncertain_logprobs: "on"`` asks anyway.
        """
        if not self._uncertain_mode(p):
            return False
        if self._probs == "":
            eng = self.engine or getattr(self.up, "engine", None)
            kind = str(getattr(eng, "kind", "") or "")
            # `on` means on, whatever the engine is (the user takes that decision, and the refusal
            # fallback below protects the turn anyway); `auto` needs a known, documented kind.
            ok = uncertain.can_ask(kind, getattr(self.cfg, "twin_uncertain_logprobs", "auto"))
            self._probs = "ask" if ok else "off"
            # third review, security BLOCKER: the capability is published HERE and nowhere earlier.
            # `engines.apply()` used to decide it from the configuration alone, so a configured-but-unused
            # alarm changed the startup summary and `/v1/strata/engine` with the protocol off.
            if eng is not None and not getattr(eng, "logprobs", ""):
                try:
                    eng.logprobs = "oai" if ok else "none"
                except Exception:                              # pragma: no cover - frozen/fake engines
                    pass
            if not ok:
                # Configuration and capability are different facts: `twin_uncertain_logprobs: "off"` is the
                # operator's decision, not a statement about the engine (fourth review, C9).
                override = str(getattr(self.cfg, "twin_uncertain_logprobs", "auto") or "auto").strip().lower()
                reason = ("configured_off" if override == "off" else
                          "engine_logprobs_undocumented" if kind else "engine_unknown")
                self.journal.log("twin_uncertain_off", conv=p.conv, engine=kind or None,
                                 reason=reason,
                                 mode=uncertain.normalize_mode(self.cfg.twin_uncertain),
                                 known=list(uncertain.ASK_KINDS),
                                 note="the uncertainty alarm needs logprobs/top_logprobs on "
                                      "/v1/chat/completions; set twin_uncertain_logprobs=\"on\" to ask anyway")
        return self._probs == "ask"

    def _engine_kind(self) -> str:
        eng = self.engine or getattr(self.up, "engine", None)
        return str(getattr(eng, "kind", "") or "")

    # llama.cpp accepts its OWN request fields on /v1/chat/completions and gives them precedence over the
    # OpenAI spellings when both are present (tools/server/server-common.cpp, request translation). The
    # proxy has to read them, or on that engine "of the shelf" it silently takes the client's data away:
    # `n_probs` is the client's own probability request, `n_cmpl` the real completion count, and
    # `n_predict` the real output allowance (fourth review, C1, P5 and C5).
    LLAMA_KIND = "llama.cpp"
    LLAMA_PROB_KEYS = ("n_probs",)
    LLAMA_CHOICE_KEYS = ("n_cmpl",)
    LLAMA_OUT_KEYS = ("n_predict",)

    def _client_probs(self, body) -> bool:
        """Does the CLIENT own the probability fields of this request?

        The two OpenAI spellings, and on llama.cpp its own native ``n_probs``: that engine accepts it on
        the chat route and returns a populated ``choices[].logprobs``, so ``observe`` added its own
        ``logprobs: true`` (which wins in the translation) and then removed the whole populated field from
        the answer the client was consuming (fourth review, C1). An explicit ``0`` is still the client's
        decision, so the test is presence, not truth.
        """
        if not isinstance(body, dict):
            return False
        if any(k in body for k in ("logprobs", "top_logprobs")):
            return True
        return self._engine_kind() == self.LLAMA_KIND and any(k in body for k in self.LLAMA_PROB_KEYS)

    def _uncertain_shape_ok(self, p, stream: bool, tools) -> bool:
        """May a request of THIS shape carry the probability fields? Journaled once per proxy.

        llama.cpp refuses ``logprobs`` when ``stream`` is true and the tools array is not empty, and the
        proxy adds its own ``recall`` tool to nearly every managed request: asking anyway would cost one
        refused round per streaming request and the alarm could never act. The decision belongs to the
        REQUEST, so the non-streaming requests of the same proxy keep asking (second review, BLOCKER).
        """
        if uncertain.shape_ok(self._engine_kind(), stream, bool(tools)):
            return True
        if not self._probs_shape_said:
            self._probs_shape_said = True
            self.journal.log("twin_uncertain_shape_skip", conv=p.conv, engine=self._engine_kind(),
                             stream=True, tools=True,
                             note="this engine refuses logprobs when stream is true and the tool array is "
                                  "not empty: the probabilities are not asked for on streaming requests "
                                  "that carry tools, and the alarm does not act on them. Non-streaming "
                                  "requests are unaffected")
        return False

    def _uncertain_choices(self, body) -> int:
        """How many completions THIS request really asks for, at least 1.

        ``n`` is the OpenAI spelling. llama.cpp's chat endpoint also accepts its own ``n_cmpl`` and gives
        it PRECEDENCE, assembling that many choices: reading only ``n`` let an ``n_cmpl: 2`` request
        through the single-choice gate, so the proxy probed it and could replace the whole response,
        throwing away the client's second choice and the tool call in it (fourth review, P5).
        """
        body = body if isinstance(body, dict) else {}

        def num(value) -> int:
            try:
                n = int(value)
            except (TypeError, ValueError):
                return 1
            return n if n > 0 else 1

        if self._engine_kind() == self.LLAMA_KIND:
            for key in self.LLAMA_CHOICE_KEYS:
                if body.get(key) is not None:
                    return num(body[key])
        return num(body.get("n") if body.get("n") is not None else 1)

    def _uncertain_single_choice(self, p, body) -> bool:
        """May the alarm touch this request at all? Only a single-choice request.

        The alarm reads choice zero and, in ``act``, replaces the whole answer with a regenerated one:
        on ``n: 2`` that threw the client's second choice and its tool call away. The limit was declared
        in the documentation but not in the code (third review, functional HIGH 9), so the check lands
        here, **before** the fields are added, the metadata stripped, the hold armed or a response
        replaced — everything the alarm does of its own accord goes through this gate.

        It journals only when the alarm is REALLY active for this request. The first version of this
        gate was consulted before the mode and capability were established, so a protocol-off streaming
        request with ``n: 2`` wrote a ``twin_uncertain_shape_skip`` row that release 0.3.38 does not
        write (fourth review, protocol-off BLOCKER introduced by the previous repair).
        """
        if self._uncertain_choices(body) <= 1:
            return True
        if not self._probs_n_said and self._probs == "ask" and self._uncertain_mode(p):
            self._probs_n_said = True
            self.journal.log("twin_uncertain_shape_skip", conv=getattr(p, "conv", None),
                             reason="multiple_choices", n=self._uncertain_choices(body),
                             note="the alarm examines and may replace choice zero only: a request asking "
                                  "for more than one completion is left exactly as it is")
        return False

    def _uncertain_body(self, p, body: dict, tools=None, stream: bool = False) -> dict:
        """The two probability fields, and only when they are due. -> the body (the SAME object when not).

        With the protocol off, the alarm off, an engine the proxy does not ask, or a request shape the engine
        documents as refused, the body comes back untouched: the request the engine receives is
        byte-identical to a build without this function. A client that asked for the probabilities itself
        keeps its own values.
        """
        if not self._uncertain_asking(p):
            return body
        if not self._uncertain_single_choice(p, body):
            return body          # n > 1: the response the client gets is not the alarm's business
        if self._client_probs(body):
            return body
        if not self._uncertain_shape_ok(p, stream, tools):
            return body
        return {**body, **uncertain.ask_fields(getattr(self.cfg, "twin_uncertain_top", 5))}

    @staticmethod
    def _uncertain_asked(body_r) -> bool:
        """Did the request really go out with the probability fields the proxy adds?"""
        return isinstance(body_r, dict) and body_r.get("logprobs") is True

    def _uncertain_stream_state(self, p, state, body, body_r=None, left=None) -> None:
        """Set the streaming flags of the alarm on ``stream_state``, for THIS physical round.

        ``twin_probs``: the proxy asked for the token probabilities, so the round collects them. Without
        this flag the streaming loop does not even look, which is what keeps the feature-off path identical.
        ``twin_hold``: in ``act`` the text of a round that could still be replaced is NOT forwarded (see
        ``_publish_held``), so the client can never receive text that is afterwards contradicted.
        ``twin_watch``: with ``twin_uncertain_abort`` the round is cut at the first locally suspect token.

        The flags are derived from ``body_r``, the body that is really going out, and they are derived
        **after** the round is planned. Deciding them once before the loop from the prepared catalog got
        them wrong whenever planning changed the request: a final round that drops the only tool is a
        legitimate shape, ``_send_body`` asks for the probabilities, the engine sends them, and the round
        was not looking — so ``_uncertain_confirm`` concluded the engine has none and stopped probing for
        the whole process (third review, functional HIGH 1).

        Three decisions of the TURN survive this per-round recomputation, because re-deriving the flags
        from the configuration alone undid them (fourth review, regressions R1 and R2 of the third
        repair):

        * ``left`` is how many interventions the turn has LEFT. At zero the round can no longer be
          replaced, so there is nothing to hold back and nothing to cut: it streams live. Re-reading
          ``twin_uncertain_max_recalls`` instead re-armed the hold and the abort after the budget was
          already spent, which cut a healthy answer and spent the redo on it.
        * ``twin_integrity`` is **latched**: once a turn has armed it, losing the capability mid-turn must
          not turn an incomplete round into a success. It is therefore not cleared below.
        * ``twin_no_watch``: once a round has been cut and is being generated again, the watch stays off
          for the rest of the turn (a second cut would refuse the answer outright).
        """
        if state is None:
            return
        for key in ("twin_probs", "twin_hold", "twin_watch"):
            state.pop(key, None)
        if not self._uncertain_mymove(p, body):
            return
        if body_r is not None:
            # the array really on the wire has already decided it: `_uncertain_body` added the fields only
            # if this round's shape allows them (native grammar splitting included, because `body_r` is
            # what `_send_body` produced)
            if not self._uncertain_asked(body_r):
                return
        elif not self._uncertain_shape_ok(p, True, getattr(p, "tools", None)):
            # the probabilities will not be asked for on this request: no collection, and above all no
            # hold — the client must not pay the latency of an intervention that cannot happen
            return
        state["twin_probs"] = True
        if self._uncertain_mode(p) != "act":
            return
        budget = int(getattr(self.cfg, "twin_uncertain_max_recalls", 0) or 0)
        if budget <= 0 or (left is not None and left <= 0):
            return
        if int(getattr(self.cfg, "twin_uncertain_k", 0) or 0) <= 0:
            # No block can ever be injected, so no round can be replaced: holding its text and cutting its
            # generation cost the client latency and, on a separate terminal chunk, a complete answer.
            # Suppress the watch (and the hold) when intervention is impossible (fourth review, P7).
            return
        state["twin_hold"] = True
        state["twin_integrity"] = True  # latched for the turn: a downgrade cannot make a partial a success
        if getattr(self.cfg, "twin_uncertain_abort", False) and not state.get("twin_no_watch"):
            state["twin_watch"] = (float(self.cfg.twin_uncertain_p), float(self.cfg.twin_uncertain_margin))
            # The output allowance the engine will really honour. Once it is spent the engine has finished
            # generating and the terminal chunk is on its way, separately on llama.cpp: cutting there threw
            # away a complete answer, so the watch stops and the terminal event is drained (P7).
            limit = self._uncertain_out_limit(body_r if isinstance(body_r, dict) else body)
            state["twin_out_max"] = int(limit) if limit else 0

    def _uncertain_mymove(self, p, body: dict) -> bool:
        """Are the probability fields of this request the PROXY's doing, rather than the client's?

        Everything the alarm does off its own bat — turning itself off, retrying a refused round, stripping
        the fields out of the client's copy — is allowed only here. A client that asks for ``logprobs``
        itself owns them: the proxy neither takes them away nor draws conclusions from them. On llama.cpp
        the native ``n_probs`` is that same request (fourth review, C1).
        """
        if not isinstance(body, dict) or self._client_probs(body):
            return False
        # The alarm's own decisions come FIRST: `_uncertain_single_choice` may journal, and with the
        # protocol off nothing of the alarm may touch the journal (fourth review, protocol-off BLOCKER).
        if not (bool(self._uncertain_mode(p)) and self._uncertain_asking(p)):
            return False
        return self._uncertain_single_choice(p, body)

    def _uncertain_probs(self, resp) -> list:
        """Token probabilities of one round, from either path (the stream collects them chunk by chunk)."""
        if not isinstance(resp, dict):
            return []
        got = resp.get("_twin_probs")
        return list(got) if got else uncertain.read_probs(resp)

    def _uncertain_strip(self, p, body: dict, resp) -> None:
        """Take the probabilities the PROXY asked for out of the client's copy of the answer.

        In ``observe`` the reply the client gets must be the reply it would have got with the feature off,
        and ``choices[].logprobs`` is part of the reply. A client that asked for them keeps them
        (``_uncertain_mymove`` is False), together with its own ``top_logprobs``.
        """
        if not isinstance(resp, dict) or not self._uncertain_mymove(p, body):
            return
        resp.pop("completion_probabilities", None)
        for ch in resp.get("choices") or ():
            if isinstance(ch, dict):
                ch.pop("logprobs", None)
                ch.pop("completion_probabilities", None)

    def _uncertain_fallback(self, p, err, body_r: dict, rnd: int, mymove: bool):
        """An engine that REFUSED a request carrying the probability fields -> the body to retry once.

        None = not our business: the caller reports the error as it always did. The turn must not be lost
        because of a field the proxy added on its own initiative, so the alarm turns itself off and the same
        round is sent again without it. ``mymove`` False (the client asked for the fields, or this request
        is not a twin request at all) always means None: the proxy never silences another client's option.

        The decision is PENDING until the fieldless retry actually answers (``_uncertain_refused`` /
        ``_uncertain_retry_failed``): an error that the retry reproduces was not about ``logprobs``, and a
        failed request is no evidence against a field (second review).
        """
        if not mymove or self._probs != "ask" or body_r.get("logprobs") is None:
            return None
        if int(getattr(err, "status", 0) or 0) not in (400, 404, 405, 413, 422, 501):
            return None
        self._probs = "retry"
        return {k: v for k, v in body_r.items() if k not in ("logprobs", "top_logprobs")}

    @staticmethod
    def _uncertain_complete(resp) -> bool:
        """Is this a COMPLETE answer? (a terminal choice, not cut and not truncated)

        Only a complete fieldless answer is evidence that the engine refuses the probability fields: a
        stream that stops halfway, or an invalid body, says nothing about them (third review, HIGH 4).
        """
        if not isinstance(resp, dict):
            return False
        if resp.get("_twin_aborted") or resp.get("_twin_truncated"):
            return False
        ch = (resp.get("choices") or [{}])[0]
        return bool(isinstance(ch, dict) and ch.get("finish_reason"))

    def _uncertain_refused(self, p, rnd: int, err, resp=None) -> None:
        """The fieldless retry answered: the refusal really was about the fields the proxy added.

        Committed only on a COMPLETE answer. Committing on a 200 whose stream ended without a terminal
        choice turned the alarm off for the whole process on the strength of a broken round (third
        review, functional HIGH 4).
        """
        if self._probs != "retry":
            return
        if resp is not None and not self._uncertain_complete(resp):
            self._probs = "ask"
            self.journal.log("twin_uncertain_retry_failed", conv=p.conv, round=rnd,
                             status=int(getattr(err, "status", 0) or 0), reason="retry_incomplete",
                             note="the request without logprobs answered but did not complete: that is "
                                  "no evidence about the field, the alarm keeps asking")
            return
        self._probs = "off"
        self.journal.log("twin_uncertain_off", conv=p.conv, reason="engine_refused", round=rnd,
                         status=int(getattr(err, "status", 0) or 0), error=str(err)[:200],
                         note="the engine refused a request carrying logprobs and answered the same round "
                              "without it: the alarm stays off")

    def _uncertain_retry_failed(self, p, rnd: int, err, reason: str | None = None, first=None) -> None:
        """The fieldless retry did not succeed: the failure says nothing about the probability fields.

        The event records the failure that really happened, and names it: the retry reproducing the SAME
        status is a different fact from the retry failing differently, and a transport error while opening
        the retry is a third one. All three used to be reported with the original status and the single
        name ``retry_same_error`` (fourth review, C9).
        """
        if self._probs != "retry":
            return
        self._probs = "ask"
        status = int(getattr(err, "status", 0) or 0)
        first_status = int(getattr(first, "status", 0) or 0) if first is not None else 0
        if reason is None:
            reason = "retry_same_error" if (first_status and status == first_status) else "retry_other_error"
        self.journal.log("twin_uncertain_retry_failed", conv=p.conv, round=rnd, reason=reason,
                         status=status, first_status=first_status or None, error=str(err)[:200],
                         note="the same round did not succeed without logprobs either: the failure is not "
                              "evidence against the field, and the alarm stays available")

    def _uncertain_confirm(self, p, resp, probs, mymove: bool) -> bool:
        """Did the engine really answer with the probabilities? False turns the alarm off for the process.

        Only an answer that HAS text counts: an answer made of tool calls alone carries no content token,
        so an empty list there says nothing about the engine. And only a request where the PROXY asked
        counts: a client that sent ``logprobs: false`` would otherwise turn the feature off for everybody.
        """
        if probs or resp.get("_twin_prob_metadata"):
            return True
        msg = ((resp.get("choices") or [{}])[0].get("message") or {}) if isinstance(resp, dict) else {}
        if msg.get("tool_calls") or not content_text(msg.get("content")).strip():
            return True
        if not mymove:
            return False
        self._probs = "off"
        self.journal.log("twin_uncertain_off", conv=p.conv, reason="engine_no_probs",
                         engine=getattr(self.engine or getattr(self.up, "engine", None), "kind", None),
                         note="the engine answered a request carrying logprobs without any token "
                              "probability: the alarm stays off")
        return False

    def _publish_held(self, emit, state, resp) -> None:
        """Release the text a held round kept back (``twin_hold``), in generation order.

        Called the moment the round is known NOT to be replaced. What is published is recorded in
        ``_sent_*`` exactly as if it had been streamed, so the internal copy the proxy remembers stays right.
        With ``twin_strip_marks`` the marks go here too: the whole text is in hand, so nothing can be split
        across chunks.
        """
        if state is None or not isinstance(resp, dict):
            return
        held = resp.pop("_twin_held", None)
        if not held:
            return
        for key in ("reasoning_content", "content"):
            text = held.get(key) or ""
            if key == "content" and text and state.get("twin_strip"):
                text = twinp.strip_marks(text)
            if not text:
                continue
            self._emit_delta(emit, state, resp, {key: text})
            k = "_sent_reasoning" if key == "reasoning_content" else "_sent_content"
            resp[k] = (resp.get(k) or "") + text

    def _uncertain_gate(self, p, resp, body, phys, rnd, st_u, emit, state, calls, mine, final,
                        asked=True, tools=None, synth=()):
        """The alarm for one round. -> ``("", None)`` = nothing to do, or a reason to run the round again:

        ``("recall", msg)``  a recall was built: the caller puts ``msg`` in the round's messages and
                             regenerates. The caller appends it, because where it goes depends on whether
                             the window guard is on (``loop``) or off (``phys``/``internal``).
        ``("redo", None)``   the generation was CUT on a suspicion (``twin_uncertain_abort``) or came back
                             without a terminal choice. What arrived is incomplete, so it must not be
                             published: the round is made again, in full, with the watch off.
        """
        if not self._uncertain_mode(p) and not (state or {}).get("twin_integrity"):
            return "", None
        delivered_calls = bool(resp.pop("_twin_delivered_calls", False))
        got = (None if resp.get("_twin_truncated") else
               self._uncertain_decide(p, resp, body, phys, rnd, st_u, emit, state, calls, mine, final,
                                      asked, tools, synth))

        if got is not None:
            return "recall", got
        if isinstance(resp, dict) and resp.pop("_twin_aborted", False):
            truncated = bool(resp.pop("_twin_truncated", False))
            # Bounded: one redo per turn. Otherwise an engine that always truncates, or always looks
            # suspect, would burn the whole round budget on regenerations.
            if (delivered_calls or resp.get("_sent_content") or resp.get("_sent_reasoning")
                    or st_u["redos"] >= 1):
                # 0.3.39, third review (functional HIGH 5): `_last_round(rnd)` is NOT a veto here. A redo
                # keeps the SAME round number (`redo_same`) and the loop has one physical iteration more
                # than the highest round number precisely to pay for it, so the single redo allowance of
                # `st_u["redos"]` is the only budget this needs. Vetoing on the last round threw away a
                # recoverable round whose allowance was untouched and nothing published.
                self.journal.log("twin_uncertain_redo", conv=p.conv, round=rnd, used=False,
                                 reason="truncated" if truncated else "abort_without_recall",
                                 note="no redo left: incomplete output is refused, never published as success")
                resp.pop("_twin_held", None)
                return "failed", None
            st_u["redos"] += 1
            if state is not None:
                state.pop("twin_watch", None)
                state["twin_no_watch"] = True   # and it stays off for the rest of the turn
            resp.pop("_twin_held", None)
            self.journal.log("twin_uncertain_redo", conv=p.conv, round=rnd, used=True,
                             reason="truncated" if truncated else "abort_without_recall",
                             note="the generation is incomplete and no recall followed: the round is "
                                  "generated again, with the abort watch off")
            return "redo", None
        return "", None

    def _last_round(self, rnd: int) -> bool:
        """True when `rnd` is the last iteration the managed loop will run: nothing could regenerate."""
        return rnd >= int(self.cfg.max_recall_rounds) + 2

    @staticmethod
    def _uncertain_has_call(resp, calls) -> bool:
        """Is this answer making a tool call, in ANY shape the released paths return?

        ``tool_calls`` is the current shape; the legacy OpenAI ``message.function_call`` is still returned
        by this tree for a client that sends a ``functions`` catalog, and ``finish_reason`` names either.
        The alarm replaces the whole message, so a call the client is about to receive has to veto the
        replacement whatever shape it arrived in: reading only the empty ``tool_calls`` list let an
        intervention erase a legacy call and its finish reason (fourth review, C3).
        """
        if calls:
            return True
        ch = (resp.get("choices") or [{}])[0] if isinstance(resp, dict) else {}
        msg = (ch.get("message") or {}) if isinstance(ch, dict) else {}
        return bool(msg.get("tool_calls") or msg.get("function_call")
                    or (isinstance(ch, dict) and ch.get("finish_reason") in ("tool_calls", "function_call")))

    @staticmethod
    def _mark_free(text: str):
        """``(public text, raw offset -> public offset or -1)`` with the model's own v1 marks removed.

        A ``<|pin …|>`` the model wrote is protocol syntax the proxy CONSUMES: it is applied to the
        conversation, not published as prose. A value that exists only inside one is therefore not an
        uncertain value of the answer, and searching on it discarded a confident answer and never applied
        that pin (fourth review, C4). The raw text stays the one v1 applies the marks on.
        ``None`` as the map means there was nothing to remove.
        """
        text = text or ""
        spans = [m["span"] for m in twinp.parse_marks(text)] if text else []
        if not spans:
            return text, None
        drop = bytearray(len(text))
        for a, b in spans:
            for i in range(max(0, int(a)), min(len(text), int(b))):
                drop[i] = 1
        out: list = []
        pos = [-1] * (len(text) + 1)
        for i, ch in enumerate(text):
            if not drop[i]:
                pos[i] = len(out)
                out.append(ch)
        pos[len(text)] = len(out)
        return "".join(out), pos

    @staticmethod
    def _inside_mark(text: str) -> bool:
        """True when the text generated so far ends INSIDE an unclosed protocol-marker opening.

        Conservative and local: it only ever SUPPRESSES an early abort, so a false positive costs a
        missed early cut (latency) and never a wrong answer. Text inside a mark the model is writing is
        protocol syntax the proxy will consume, not published prose (fourth review, C4).
        """
        text = text or ""
        i = text.rfind("<|")
        return i >= 0 and text.find("|>", i) < 0

    @staticmethod
    def _public_context(text: str, public: str, pos, span, n: int) -> str:
        """``twin_uncertain_context`` characters around a span, taken from the SURVIVING public text."""
        if pos is None or span.start < 0:
            return uncertain.context_of(text, span, n)
        keep = [pos[i] for i in range(span.start, min(span.end, len(pos) - 1)) if pos[i] >= 0]
        if not keep:
            return span.text
        return public[max(0, keep[0] - int(n)):keep[-1] + 1 + int(n)]

    def _uncertain_out_limit(self, body):
        """The output allowance the ENGINE will really honour for the next physical request, or ``None``.

        ``None`` means it cannot be certified and the alarm declines: llama.cpp gives its own
        ``n_predict`` PRECEDENCE over ``max_tokens``, so the alarm and the guard priced 256 output tokens
        while the engine was free to generate 4,600 and the regenerated request ran past the window
        (fourth review, C5). A native limit on an engine whose precedence the proxy does not know, or an
        unbounded one, is equally uncertified.
        """
        body = body if isinstance(body, dict) else {}
        want = int(body.get("max_completion_tokens") or body.get("max_tokens") or 0)
        native = [body[k] for k in self.LLAMA_OUT_KEYS if body.get(k) is not None]
        if not native:
            return want
        if self._engine_kind() != self.LLAMA_KIND:
            return None
        try:
            n = int(native[0])
        except (TypeError, ValueError):
            return None
        if n < 0:
            return None                 # "generate until the context is full": nothing to reserve against
        return max(want, n)

    def _uncertain_count(self, p, msgs, tools, body, synth=()) -> int:
        """The alarm's own dry count: the prompt the NEXT physical request will really build.

        That request is not spelled like this body. When the client asks ``preserve_thinking: false`` the
        proxy removes exactly what the client asked to remove and tells the engine to preserve the rest
        (:func:`render.drop_thinking`), so admission has to count the messages that transformation leaves,
        with ``preserve_thinking: true``. Counting the client's original kwargs with a synthetic trailing
        user message made the renderer exclude the reasoning of the tool turn in progress, and the
        physical guard then refused a prompt some 500 tokens larger — a refusal **before** the HTTP
        request, after the completed answer had already been discarded (fourth review, R3).

        A count the guard could not certify is a refusal, not a pass: ``WindowGuard.count`` falls back to
        an estimate and increments ``count_errors``, and the physical ``enforce`` refuses on exactly that
        increment. Treating a numeric fallback as certified accepted an intervention the guard would then
        reject (fourth review, R3, second half).
        """
        kw = dict(template_kwargs(body) or {})
        if getattr(p, "twin", "") and kw.get("preserve_thinking") is False:
            msgs = drop_thinking(msgs, synthetic=synth)
            kw["preserve_thinking"] = True
        tail = getattr(self, "_twin_tail", None)
        if tail is not None and not any(m is tail for m in msgs):
            msgs = list(msgs) + [tail]
        errors = self.wguard.count_errors
        total = self.wguard.count(msgs, tools, kw)
        if self.wguard.count_errors != errors:
            raise PromptCountError(str(self.wguard.count_error or "")[:180] or "prompt could not be counted")
        return int(total)

    def _uncertain_decide(self, p, resp, body, phys, rnd, st_u, emit, state, calls, mine, final,
                          asked=True, tools=None, synth=()):
        """The recall message for this round, or None. Every decision is journaled.

        Order:

        1. mode off, the round did not actually carry the fields, or the engine gave no probabilities ->
           nothing (and the capability is confirmed once);
        2. ``observe`` -> the low-confidence spans go in the journal and the answer is left ALONE;
        3. ``act``: only a pure text answer (no tool call at all: a call the client already received cannot
           be taken back, and a round that called the proxy's own tools is going to be superseded by the
           recall loop anyway), not a final round, not the last iteration of the loop, and only while the
           per-turn budget lasts;
        4. the first FACTUAL span that could be LOCATED in the answer and whose search finds relevant hidden
           blocks wins.
        """
        mode = self._uncertain_mode(p)
        if not mode:
            return None
        probs = self._uncertain_probs(resp)
        # The fields have to have been in THIS request: a round the proxy deliberately sent without them
        # (an engine that refuses the streaming-with-tools shape) says nothing about the engine, and must
        # not turn the feature off for the requests the engine does support (second review, BLOCKER).
        mymove = self._uncertain_mymove(p, body) and bool(asked)
        if not mymove:
            return None  # client-owned probability fields never authorize observation or replacement
        # Stripped FIRST: the fields the proxy asked for are the proxy's, and they leave the client's copy
        # whatever the proxy then decides about them (an ignored probe used to keep them in the answer).
        self._uncertain_strip(p, body, resp)
        if not self._uncertain_confirm(p, resp, probs, mymove):
            return None
        if not probs:
            return None
        msg = (resp.get("choices") or [{}])[0].get("message") or {}
        text = content_text(msg.get("content"))
        offs, exact = uncertain.align(probs, text)
        spans = uncertain.spans(probs, text, float(self.cfg.twin_uncertain_p),
                                float(self.cfg.twin_uncertain_margin))
        # `act` only looks at the spans it could PLACE in the answer: an engine that also reports the
        # probabilities of the reasoning tokens would otherwise let an uncertain thought replace a
        # perfectly confident answer.
        facts = uncertain.factual(spans, located_only=True)
        aligned = exact or any(a >= 0 for a, _ in offs)
        if spans:
            kept = spans[:JOURNAL_SPANS]
            contexts = [uncertain.context_of(text, s, int(self.cfg.twin_uncertain_context)) for s in kept]
            df = self.mgr.uncertain_df([s.text for s in kept] + contexts, p.conv)
            n_terms = int(self.cfg.twin_uncertain_terms
                          if self.cfg.twin_uncertain_terms is not None else 8)
            observed = [{**self._span_summary(s), "terms": uncertain.query_terms(s.text, ctx, df, n_terms)}
                        for s, ctx in zip(kept, contexts)]
            self.journal.log("twin_uncertain_spans", conv=p.conv, round=rnd, mode=mode,
                             tokens=len(probs), spans=observed, reported=len(spans),
                             factual=len(facts), aligned=aligned, exact=exact,
                             p=float(self.cfg.twin_uncertain_p),
                             margin=float(self.cfg.twin_uncertain_margin))
        if not aligned and spans:
            self.journal.log("twin_uncertain_unaligned", conv=p.conv, round=rnd, tokens=len(probs),
                             chars=len(text),
                             note="the engine's token list does not line up with the answer: no position "
                                  "is guessed and act does not intervene")
        if mode != "act" or not facts or not aligned:
            return None
        if len(resp.get("choices") or []) > 1:
            # The envelope the engine returned already carries alternatives, whatever this request asked
            # for in whatever spelling: replacing it would throw them away (fourth review, P5).
            self.journal.log("twin_uncertain_skipped", conv=p.conv, round=rnd, spans=len(facts),
                             reason="multiple_choices_returned", choices=len(resp["choices"]),
                             note="the engine returned more than one choice: the alarm examines and can "
                                  "only replace choice zero, so this response is left exactly as it is")
            return None
        # The model's own v1 marks are syntax the proxy consumes, not published prose: a value that only
        # exists inside one is not an uncertain value of the answer (fourth review, C4).
        public, markmap = self._mark_free(text) if p.twin else (text, None)
        if markmap is not None:
            facts = [s for s in facts if s.start < 0
                     or any(markmap[i] >= 0 for i in range(s.start, min(s.end, len(markmap) - 1)))]
            if not facts:
                self.journal.log("twin_uncertain_skipped", conv=p.conv, round=rnd, mode=mode,
                                 reason="only_protocol_syntax",
                                 note="every actionable span falls inside a protocol mark the proxy "
                                      "consumes: the published answer carries no uncertain value")
                return None
        last = self._last_round(rnd)
        if self._uncertain_has_call(resp, calls) or final or last \
                or st_u["done"] >= int(self.cfg.twin_uncertain_max_recalls or 0):
            self.journal.log("twin_uncertain_skipped", conv=p.conv, round=rnd, spans=len(facts),
                             reason=("internal_calls" if mine else "tool_calls")
                             if self._uncertain_has_call(resp, calls)
                             else ("final_round" if final else ("no_round_left" if last else "budget")))
            return None
        # What the answer will be allowed to ask for in the NEXT round: with the window guard off nobody
        # will shrink it, so the room has to be measured against the real response budget and not against
        # the floor, or the regeneration would be the request that does not fit. The catalog priced here is
        # the one the round really sent, not the client's list: a rendered override makes them different
        # prompts, and the alarm must not accept an injection the next physical request cannot carry
        # (second review, functional HIGH).
        tools_eff = tools if tools is not None else p.tools
        # the alarm prices the catalog the engine will RENDER (the client's override wins), which is the
        # same resolution the physical guard applies on the way out (third review, HIGH 2)
        tools_eff = self._uncertain_catalog(body, tools_eff)
        # the output allowance the engine will really honour, which on llama.cpp is its own `n_predict`
        # and not `max_tokens` (fourth review, C5)
        want = self._uncertain_out_limit(body)
        if want is None:
            self.journal.log("twin_uncertain_skipped", conv=p.conv, round=rnd, mode=mode,
                             reason="output_limit_uncertain",
                             note="the request carries a native output limit whose precedence this engine "
                                  "does not document, or an unbounded one: the regenerated request cannot "
                                  "be promised the window, so the intervention is declined")
            return None
        guard_on = bool(getattr(self.cfg, "window_guard", True)) and bool(self.cfg.window)
        reserve = max(self._answer_floor(body), want)
        margin = max(int(self.cfg.reserve), self.wguard.margin if guard_on else 0)
        try:
            prompt_now = self._uncertain_count(p, phys, tools_eff, body, synth)
        except Exception as e:  # noqa: BLE001
            self.journal.log("twin_uncertain_skipped", conv=p.conv, round=rnd, mode=mode,
                             reason="count_failed", error=str(e)[:200],
                             note="the current prompt could not be counted with a certified count: the "
                                  "intervention is refused rather than accepted on an estimate")
            return None
        room = int(self.cfg.window) - margin - reserve - prompt_now - 64
        budget = min(int(self.cfg.twin_uncertain_max_tokens), max(0, room))
        # The hidden set and the document frequencies do not change inside a round, and the number of
        # SEARCHES is bounded on its own: the intervention ceiling counts successes, so without this an
        # answer repeating thousands of low-confidence words would repeat the archive and SQL work for each
        # one of them (second review, security HIGH).
        hidden = self.mgr._hidden_rids(p.client_msgs, p.hs, p.start, exact_only=True)
        tried: set = set()
        attempts = 0
        max_attempts = max(1, int(getattr(self.cfg, "twin_uncertain_max_searches", 0) or
                                  UNCERTAIN_MAX_SEARCHES))
        for span in facts:
            ctx = self._public_context(text, public, markmap, span,
                                       int(self.cfg.twin_uncertain_context))
            key = (span.text, ctx)
            if key in tried:
                continue                      # the same span text and context give the same search
            tried.add(key)
            if attempts >= max_attempts:
                self.journal.log("twin_uncertain_skipped", conv=p.conv, round=rnd, spans=len(facts),
                                 searched=attempts, reason="search_budget",
                                 note="the per-round search budget is spent: no more archive work for "
                                      "this round (the intervention budget counts successes only)")
                return None
            attempts += 1
            inj, info = self.mgr.uncertain_recall(p.conv, p.client_msgs, p.hs, p.start, span, ctx, budget,
                                                  already=st_u["rids"], max_idx=st_u["max_idx"],
                                                  hidden=hidden)
            if inj is None:
                self.journal.log("twin_uncertain_skipped", conv=p.conv, round=rnd, mode=mode, **info)
                if info.get("reason") in ("nothing_hidden", "k_zero"):
                    return None               # true for every span of this round: stop here
                continue
            if not self._uncertain_fits(p, phys, body, inj, tools_eff, reserve, margin, synth):
                info = {**info, "reason": "no_room_assembled"}
                self.journal.log("twin_uncertain_skipped", conv=p.conv, round=rnd, mode=mode, **info)
                continue
            st_u["done"] += 1
            st_u["rids"].update(x["rid"] for x in info["pieces"])
            if state is not None and st_u["done"] >= int(self.cfg.twin_uncertain_max_recalls or 0):
                # no intervention left: the next round has nothing to hold back and streams live. The
                # next round's `_uncertain_stream_state` is told the same thing through `left`, which is
                # what makes the decision survive the per-round recomputation (fourth review, R1).
                state.pop("twin_hold", None)
                state.pop("twin_watch", None)
            if isinstance(resp, dict):
                resp.pop("_twin_held", None)      # the generation is dropped: the client never saw it
            self.journal.log("twin_uncertain_recall", conv=p.conv, round=rnd, mode=mode,
                             aborted=bool(resp.get("_twin_aborted")), dropped_chars=len(text),
                             interventions=st_u["done"], **info)
            if emit:
                info_text = ("\n[gestore del contesto: allarme incertezza, risposta rigenerata con il testo "
                             "d'archivio]\n" if p.lang == "it" else
                             "\n[context manager: uncertainty alarm, answer regenerated with the archived "
                             "text]\n")
                self._emit_delta(emit, state, resp, {"reasoning_content": info_text})
                # what the proxy says about itself is not the model's: the internal copy must strip it, or
                # the next round would carry it back as if the model had thought it
                resp["_sent_reasoning"] = (resp.get("_sent_reasoning") or "") + info_text
            return inj
        return None

    @staticmethod
    def _span_summary(span) -> dict:
        """What one span puts in the journal: its TEXT only when it was located in the public answer.

        An unaligned probability token is not part of the answer the client received — it can be a reasoning
        token, or an arbitrary payload an engine attached to a two-character reply — and writing its text in
        the journal turns the journal into a channel of whatever the engine wants to put there. The span is
        still recorded, by count and digest, so the event stays diagnosable (second review, security).
        """
        s = span.summary()
        if span.start < 0:
            text = s.pop("text", "") or ""
            s["chars"] = len(text)
            s["digest"] = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12]
        return s

    def _uncertain_fits(self, p, phys, body, inj, tools_eff, reserve: int, margin: int, synth=()) -> bool:
        """Dry count of the request the intervention would really produce. False = do not intervene.

        The budget above is a ceiling on the injected TEXT; this is the assembled candidate prompt, with the
        message rendered as the physical boundary will render it and the output reserve the next round will
        ask for. An injection accepted on an estimate that the guard then recounts differently costs the
        user a completed answer (second review, functional HIGH).

        The candidate is built in the NEXT round's wire order: the protocol tail is rebuilt after the
        insert, because that is where the next physical request will put it. Appending the insert after the
        old tail priced a prompt with the tail in the wrong place (third review, functional HIGH 2). A count
        that cannot be made is a refusal, not a pass: the intervention is optional and the answer is not,
        and a numeric fallback the guard did not certify is not a count (fourth review, R3).
        """
        try:
            rendered = self.mgr._twin_safe_internal(inj) if p.twin else inj
            tail = getattr(self, "_twin_tail", None)
            cand = [m for m in phys if tail is None or m is not tail]
            cand.append(rendered)
            if tail is not None:
                cand.append(tail)           # the tail closes the prompt in the round really sent
            # the insert is the proxy's own message: `drop_thinking` must not read it as the client's
            # last question while the candidate is being counted (third review HIGH 10, fourth review R3)
            total = self._uncertain_count(p, cand, self._uncertain_catalog(body, tools_eff), body,
                                          set(synth or ()) | {id(rendered)})
        except Exception as e:  # noqa: BLE001
            # fail closed: without a certified count the physical guard cannot promise the reserve, and
            # losing a completed answer costs more than skipping an optional intervention (HIGH 2)
            self.journal.log("twin_uncertain_skipped", conv=p.conv, reason="count_failed",
                             error=str(e)[:200],
                             note="the candidate prompt could not be counted: the intervention is "
                                  "refused rather than accepted on an uncertified count")
            return False
        return total + reserve + margin <= int(self.cfg.window)

    def _check_floor(self, p, phys0, body, floor, st) -> None:
        """F (0.3.5): explicit check P0 + F + margin <= W before the loop. prepare() tries a segment switch but does
        not certify it; when it does not hold the answer cannot get F: no search at all (the round is final), the
        answer gets what is left (enforce lowers max_tokens; below 1 token the request is refused), journaled."""
        W, M = int(self.cfg.window), self.wguard.margin
        P0 = self._wcount(phys0, self._final_tools(p, phys0), body)
        if P0 + floor + M > W:
            st.floor_short = True
            st.close("floor_short")
            self.wguard._log(action="floor_short", where="prepare", conv=p.conv, prompt=P0, floor=floor,
                             room=W - M - P0)

    def _frame_tokens(self, p, phys, body) -> int:
        """H of INV-3: what one more result adds besides its text (the tool message frame) + the closing note."""
        empty = {"role": "tool", "tool_call_id": "x", "content": ""}
        try:
            frame = max(0, self._wcount(phys + [empty], p.tools, body) - self._wcount(phys, p.tools, body))
        except Exception:  # noqa: BLE001
            frame = 16
        note = FINAL_NOTE_IT if p.lang == "it" else FINAL_NOTE_EN
        return frame + self.tc.count(note)

    def _remove(self, p, loop, question, bands, cause, sink, st=None, fits=None) -> bool:
        """Remove ONE piece of `loop` from the given bands (first of removal_order); False when none is left."""
        policy = getattr(self.cfg, "recall_removal", "value")
        order = removal_order(loop, self.tc.count, question, policy, rn=p.recall_name, lang=p.lang, bands=bands)
        if not order:
            return False
        pc = order[0]
        remove_piece(loop, pc, p.recall_name, p.lang, self.tc.count)
        e = removal_entry(pc, cause, self.tc.count(pc["text"]))
        sink.append(e)
        if st is not None and pc["kind"] == "result" and pc.get("copy") is None:
            st.evidence_lost.append(e)
        return True

    def _plan_round(self, p, phys0, loop, body, rnd, floor, question, state=None):
        """Before each round of the recall loop (0.3.5, window.py INV-3/INV-4). Mutates `loop` and returns (final,
        tools for the round).
        Search round (rnd < max_recall_rounds, search not closed): P + max(S, CALL_ALLOWANCE + R + F) + H + margin
        <= W after removing ONLY verified copies and finished reasoning; otherwise final.
        Final round: P + F + margin <= W, reached by removing bands 0-1, then reducing/cancelling the NEWEST group
        (the search round that just ran: its results were never seen by the model), and only as an emergency C2
        (whole older rounds, those without protected pieces first), journaled with cause and sources."""
        st = state if state is not None else SearchState()
        W, M = int(self.cfg.window), self.wguard.margin
        policy = getattr(self.cfg, "recall_removal", "value")
        r_search, r_final, r_group, r_c2 = [], [], [], []

        def fits(extra, tools):
            return self._wcount(phys0 + clean(loop), tools, body) + extra + M <= W

        search_ok = rnd < self.cfg.max_recall_rounds and not st.force_final
        reason = "" if search_ok else (st.reason or "round_limit") if st.force_final else "round_limit"
        final = not search_ok
        extra = 0
        # issue #90: l'array del giro include gli schemi già caricati, così la guardia di spazio li CONTA
        tools_now = self.mgr.promote_tools(p.tools, p.catalog, phys0 + clean(loop),
                                           split=getattr(p, "grammar_tools", None) is not None)
        if search_ok:
            H = self._frame_tokens(p, phys0 + clean(loop), body)
            extra = max(st.s_est, CALL_ALLOWANCE + RESULT_R + floor) + H
            while not fits(extra, tools_now):
                if not self._remove(p, loop, question, SEARCH_BANDS, "search", r_search):
                    final, reason = True, "space"
                    break
        tools = tools_now
        if final:
            # closed for space or for the round limit: no internal tools (a recall there would be dropped and the
            # answer left empty); the model is told why
            tools = self._final_tools(p, phys0 + clean(loop))
            note = ""
            if loop and loop[-1].get("role") == "tool" and not loop[-1].get("_final_note") and rnd > 0:
                if reason == "round_limit":
                    note = LIMIT_NOTE_IT if p.lang == "it" else LIMIT_NOTE_EN
                else:
                    note = FINAL_NOTE_IT if p.lang == "it" else FINAL_NOTE_EN
            need = floor + (self.tc.count(note) if note else 0)
            while not fits(need, tools):
                if not self._remove(p, loop, question, SEARCH_BANDS, "final", r_final):
                    break
            if not fits(need, tools):
                self._shrink_newest(p, loop, question, r_group, fits, need, tools)
            if note and loop and loop[-1].get("role") == "tool" and not loop[-1].get("_final_note"):
                loop[-1] = {**loop[-1], "content": _txt(loop[-1].get("content")) + note, "_final_note": note}
            if not fits(floor, tools):
                # emergency (an estimate gone wrong, or P0 itself too big): results that are not copies, the ones
                # without the question's identifiers first; then C2, whole rounds. Every loss is journaled.
                while not fits(floor, tools):
                    if not self._remove(p, loop, question, (2, 3), "final_emergency", r_c2, st):
                        break
            if not fits(floor, tools):
                # C2 (emergency): whole rounds (call + results); rounds without protected pieces first, oldest first
                self._c2(p, loop, question, r_c2, fits, floor, tools, st)
        st.final_reason = reason if final else ""
        removed = r_search + r_final + r_group + r_c2
        if removed or final:
            P = self._wcount(phys0 + clean(loop), tools, body)
            if removed or (final and rnd > 0):
                self.wguard._log(action="final" if final else "remove", where="round", conv=p.conv, round=rnd,
                                 policy=policy, reason=reason or None,
                                 removed=[[e["kind"], e["round"], e["tokens"]] for e in removed],
                                 protected=[[e["kind"], e["round"], e["tokens"]] for e in removed if e["protected"]],
                                 removed_search=r_search, removed_final=r_final, newest_group=r_group, c2=r_c2,
                                 noncopy_search=sum(1 for e in r_search if e["kind"] == "result" and not e["copy"]),
                                 evidence_lost=len(st.evidence_lost), s_est=st.s_est, extra=extra or None,
                                 prompt=P, floor=floor, fits=P + floor + M <= W)
        return final, tools

    def _no_think_body(self, body: dict) -> dict:
        """0.3.6: the body of the last final attempt: reasoning off the way Strata (and llama.cpp) honour it -
        chat_template_kwargs.enable_thinking=false, which wins over reasoning_effort in the template (render.py
        template_kwargs, as Strata's frontend); no thinking budget (it would have nothing to bound).
        tool_choice=none forbids even tools remembered from earlier messages; schemas stay stable."""
        ctk = body.get("chat_template_kwargs") if isinstance(body.get("chat_template_kwargs"), dict) else {}
        out = {**body, "tool_choice": "none", "chat_template_kwargs": {**ctk, "enable_thinking": False}}
        out.pop("reasoning_budget_tokens", None)
        return out

    def _final_retry(self, p, phys0, loop, body, rnd, floor, question, st, msg, mine, tools,
                     attempt: int = 1, ref_body=None) -> bool:
        """0.3.5: a final round answered with internal calls only (recall not offered, called anyway). Adds to the
        loop the assistant message with those calls (reasoning reduced to its conclusion line, as for a finished
        round) and, for each call, a short result with the closing notice (FINAL_NOTE for space, LIMIT_MSG for the
        round limit); nothing is searched. The new attempt is a normal final call (client tools only) and must pass
        the same check P + F + margin <= W - when the final call itself could not give F (floor_short), it must give
        at least the room the first attempt had. To pay for the added cost only verified copies and finished
        reasoning are removed (bands 0-1, never evidence); if it still does not fit the loop is restored and False is
        returned (an explicit failure notice is returned if no public text remains). Journal: final_recall_retry.
        0.3.6: attempt 2 (the last) is made only after attempt 1 returned internal calls only: its calls are answered
        with ANSWER_NOW (answer now, in the requested format, no tools) and `body` is the reasoning-off body, so the
        same check P + F + margin <= W is made with the template the engine will render; the answer room `need` is the
        one of the previous final call (`ref_body`, its own template), never less. If the calls + ANSWER_NOW do not
        fit even after removing bands 0-1, the last attempt goes BARE: the calls leave (as in a cancelled group), the
        prompt is the one of the previous final call with the reasoning off - ANSWER_NOW is appended to the last
        result only if it fits - and the same check is made (bands 0-1 only). Journal: attempt, thinking_off, bare."""
        W, M = int(self.cfg.window), self.wguard.margin
        reason = st.final_reason or st.reason or "round_limit"
        before = self._wcount(phys0 + clean(loop), tools, body)
        before_ref = before if ref_body is None or ref_body is body else \
            self._wcount(phys0 + clean(loop), tools, ref_body)
        need = max(1, min(floor, W - M - before_ref))
        if attempt >= FINAL_ATTEMPTS:
            text = (ANSWER_NOW_IT if p.lang == "it" else ANSWER_NOW_EN).replace("{rn}", p.recall_name)
        elif reason == "round_limit":
            text = (LIMIT_MSG if p.lang == "it" else LIMIT_MSG_EN).replace("{rn}", p.recall_name)
        else:
            text = (FINAL_NOTE_IT if p.lang == "it" else FINAL_NOTE_EN).strip()
        snap = list(loop)
        amsg = {"role": "assistant", "content": msg.get("content") or "", "tool_calls": list(mine)}
        r = msg.get("reasoning_content")
        if isinstance(r, str) and r.strip():
            amsg["reasoning_content"] = conclusion(r)
            amsg["_reasoning_cut"] = True
        loop += [amsg] + [{"role": "tool", "tool_call_id": c.get("id"), "content": text, "_keep": True,
                           "_final_note": text,
                           **({TWIN_RENDERED: True} if getattr(p, "twin", "") else {})} for c in mine]
        removed: list = []

        def fits():
            return self._wcount(phys0 + clean(loop), tools, body) + need + M <= W
        while not fits():
            if not self._remove(p, loop, question, SEARCH_BANDS, "final_retry", removed, st):
                break
        ok = fits()
        bare = False
        if not ok and attempt >= FINAL_ATTEMPTS:
            # 0.3.6: the last attempt without the calls (no added cost but the reasoning-off template)
            loop[:] = snap
            removed = []
            while not fits():
                if not self._remove(p, loop, question, SEARCH_BANDS, "final_retry", removed, st):
                    break
            ok = bare = fits()
            if ok and loop and loop[-1].get("role") == "tool":
                last = loop[-1]
                loop[-1] = {**last, "content": _txt(last.get("content")) + "\n[" + text + "]",
                            "_final_note": (last.get("_final_note") or "") + "\n[" + text + "]"}
                if not fits():
                    loop[-1] = last
        after = self._wcount(phys0 + clean(loop), tools, body) if ok else before
        if ok:
            st.close(reason)              # the next round is final for the same reason (never a search again)
        else:
            loop[:] = snap                # nothing removed to pay for an attempt that is not made
        self.journal.log("final_recall_retry", conv=p.conv, round=rnd, reason=reason, used=ok, calls=len(mine),
                         attempt=attempt, thinking_off=template_kwargs(body).get("enable_thinking") is False,
                         bare=bare,
                         names=sorted({(c.get("function") or {}).get("name") for c in mine}),
                         prompt_before=before, prompt=after, need=need, floor=floor,
                         removed=[[e["kind"], e["round"], e["tokens"], e["band"]] for e in removed] if ok else [],
                         evidence_lost=len(st.evidence_lost))
        return ok

    def _shrink_newest(self, p, loop, question, sink, fits, need, tools) -> None:
        """The newest group (last assistant call + its results) does not fit with F: its results become receipts
        (newest first), then the group is cancelled as a whole - the cost of the search that was just admitted,
        never an older piece of evidence (Sol, correction 2)."""
        j = max((k for k, m in enumerate(loop) if m.get("role") == "assistant"), default=None)
        if j is None:
            return
        for pc in sorted([pc for pc in pieces(loop) if pc["i"] > j and pc["kind"] == "result"],
                         key=lambda x: -x["i"]):
            if fits(need, tools):
                return
            pc["band"] = None
            remove_piece(loop, pc, p.recall_name, p.lang, self.tc.count)
            sink.append(removal_entry(pc, "newest_group_receipt", self.tc.count(pc["text"])))
        if not fits(need, tools):
            n = sum(self.tc.count(_txt(m.get("content"))) for m in loop[j:])
            del loop[j:]
            sink.append({"kind": "group", "round": sum(1 for m in loop if m.get("role") == "assistant"),
                         "tokens": n, "band": None, "copy": False, "protected": False,
                         "cause": "newest_group_cancelled", "sources": []})

    def _c2(self, p, loop, question, sink, fits, floor, tools, st) -> None:
        """Emergency C2: drop whole rounds until the final call fits (P -> P0). Rounds without protected pieces go
        first (oldest first), then the others; every drop is recorded with what it carried."""
        q = idents(question)
        while loop and not fits(floor, tools):
            starts = [k for k, m in enumerate(loop) if m.get("role") == "assistant"] or [0]
            groups = [(s0, (starts + [len(loop)])[n + 1]) for n, s0 in enumerate(starts)]
            if starts[0] > 0:
                groups.insert(0, (0, starts[0]))

            def prot(g):
                return any(m.get("role") == "tool" and not m.get("_receipt") and idents(_txt(m.get("content"))) & q
                           for m in loop[g[0]:g[1]])
            g = next((g for g in groups if not prot(g)), groups[0])
            res = [m for m in loop[g[0]:g[1]] if m.get("role") == "tool" and not m.get("_receipt")]
            e = {"kind": "round", "round": sum(1 for m in loop[:g[0]] if m.get("role") == "assistant"),
                 "tokens": sum(self.tc.count(_txt(m.get("content"))) for m in loop[g[0]:g[1]]), "band": None,
                 "copy": False, "protected": prot(g), "cause": "c2_emergency",
                 "sources": sorted({s[1] for m in res for s in (m.get("_src") or []) if len(s) > 1})[:8],
                 "results": len(res)}
            del loop[g[0]:g[1]]
            sink.append(e)
            if res:
                st.evidence_lost.append(e)

    def _result_cap(self, p, phys0, loop, new, body, floor) -> int:
        """Room for one more result now: W - margin - F - closing note - P(with an empty result)."""
        W, M = int(self.cfg.window), self.wguard.margin
        empty = {"role": "tool", "tool_call_id": "x", "content": ""}
        note = FINAL_NOTE_IT if p.lang == "it" else FINAL_NOTE_EN
        base = self._wcount(phys0 + clean(loop + new) + [empty], p.tools, body)
        return max(0, W - M - floor - self.tc.count(note) - base)

    def _free_search(self, p, phys0, loop, new, body, rnd, floor, question, need, where):
        """Free bands 0-1 (verified copies, finished reasoning - this round's included) of loop + new until the
        room for a result reaches `need` (Argon: need, not a smaller want). Never a non-copy result."""
        cap = self._result_cap(p, phys0, loop, new, body, floor)
        removed = []
        while cap < need:
            both = loop + new
            if not self._remove(p, both, question, SEARCH_BANDS, where, removed):
                break
            loop[:] = both[:len(loop)]
            new[:] = both[len(loop):]
            cap = self._result_cap(p, phys0, loop, new, body, floor)
        if removed:
            self.wguard._log(action="remove", where="result", conv=p.conv, round=rnd,
                             policy=getattr(self.cfg, "recall_removal", "value"),
                             removed=[[e["kind"], e["round"], e["tokens"]] for e in removed],
                             protected=[[e["kind"], e["round"], e["tokens"]] for e in removed if e["protected"]],
                             removed_search=removed,
                             noncopy_search=sum(1 for e in removed if e["kind"] == "result" and not e["copy"]),
                             cap=cap, need=need)
        return cap

    def _batch_result_cap(self, p, phys0, loop, new, body, rnd, floor, question, state, remaining):
        """Share current result room, reusing unused shares, without changing window/floor invariants.

        Reserve RESULT_R per pending id (including this one), plus conservative message frames. If those
        shares and the next round's INV-3 reserve fit, keep that round too. Otherwise spend the reserve on
        this batch, fairly; tiny windows still go through the normal no-room path. Only bands 0-1 may be freed.
        """
        H = self._frame_tokens(p, phys0 + clean(loop + new), body)
        frames = (remaining - 1) * H
        future = (max(state.s_est, CALL_ALLOWANCE + RESULT_R + floor) + H - floor
                  if rnd + 1 < self.cfg.max_recall_rounds else 0)
        minimum = min(RESULT_R, self.cfg.recall_max_tokens)
        room = self._free_search(p, phys0, loop, new, body, rnd, floor, question,
                                 remaining * minimum + frames + future, "batch")
        reserve = future if room >= remaining * minimum + frames + future else 0
        cap = min(self.cfg.recall_max_tokens, max(0, room - frames - reserve) // remaining)
        self.journal.log("recall_batch_budget", conv=p.conv, round=rnd, remaining=remaining,
                         room=room, frames=frames, future=reserve, cap=cap)
        return cap

    def _fit_result(self, p, phys0, loop, new, body, rnd, floor, question, a, out, meta, last_user, state=None,
                    result_limit=None):
        """A recall result never takes the room the answer floor (and the closing note) needs (0.3.5):
        cap = W - margin - F - note - P(with an empty result). If the result does not fit, only verified copies and
        finished reasoning (this round's too) are removed, up to what the result needs; then the leaf selector
        (whole blocks); then, with cap >= NOTICE_MIN, a strict cut (the sources become `cut`); below that the
        result is replaced by a short "no room" notice that fits the cap (meta cleared, search closed), or - when
        not even the notice fits - None: the call leaves the group.
        Returns (text, sources, closing note or None) or None."""
        st = state if state is not None else SearchState()
        need = self.tc.count(out)
        cap = self._free_search(p, phys0, loop, new, body, rnd, floor, question, need, "result")
        if result_limit is not None:
            cap = min(cap, result_limit)  # a retry must not consume another id's or the next round's share
        if need <= cap:
            return out, sources_from_meta(meta), None
        # Retry id paging (and the optional leaf selector) in the actual remaining window budget.
        if cap >= NOTICE_MIN:
            meta.clear()
            out = self.mgr.recall(p.conv, a, max_idx=last_user, meta=meta, max_tokens=cap)
            need = self.tc.count(out)
            if need <= cap:
                return out, sources_from_meta(meta), None
        if cap >= NOTICE_MIN:
            note = "\n[...tagliato per spazio]" if p.lang == "it" else "\n[...cut for space]"
            cut = self.wguard.fit_text(out, cap, note)
            self.journal.log("recall_trimmed", conv=p.conv, room=cap, round=rnd, guard=True)
            if cut:
                return cut, sources_from_meta(meta, cut=True), None
        meta.clear()
        st.close("no_room_for_result")
        notice = (NO_ROOM_IT if p.lang == "it" else NO_ROOM_EN).format(rn=p.recall_name, n=need)
        self.journal.log("recall_no_room", conv=p.conv, round=rnd, cap=cap, need=need,
                         notice=self.tc.count(notice) <= cap)
        if self.tc.count(notice) > cap:
            return None
        return notice, [], notice

    def _fit_other(self, p, phys0, loop, new, body, rnd, floor, question, out, state):
        """Results that are not recall output (tool definitions loaded by the pager, receipt-guard notices) pass the
        same check (0.3.5): they fit whole after freeing bands 0-1, or the call leaves the group and the search is
        closed (a cut definition would be useless)."""
        need = self.tc.count(out)
        cap = self._free_search(p, phys0, loop, new, body, rnd, floor, question, need, "other")
        if need <= cap:
            return out
        state.close("no_room_for_tool_result")
        self.journal.log("recall_no_room", conv=p.conv, round=rnd, cap=cap, need=need, other=True)
        return None

    def _emit_delta(self, emit, state, resp, delta):
        if state is None:
            return
        base = {"id": resp.get("id") or "chatcmpl-" + uuid.uuid4().hex[:24], "object": "chat.completion.chunk",
                "created": resp.get("created") or int(time.time()), "model": resp.get("model")}
        if not state["sent_role"]:
            emit({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""},
                                       "finish_reason": None}]})
            state["sent_role"] = True
        emit({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})

    def _run_round(self, p, body_r, phys, rnd, tools_r, no_think, emit, stream_state):
        """One round to the engine, streaming or not (lifted out so the uncertainty fallback can repeat it)."""
        if emit:
            return self._round({**answerfix.stream_body(self, p, body_r, phys, rnd, tools_r, no_think),
                                "messages": answerfix.outbound(phys, twin=bool(p.twin)), "tools": tools_r}, emit, stream_state)
        return answerfix.chat(self, p, body_r, phys, rnd, tools_r, no_think)

    def _round(self, body, emit, state):
        """Un giro in streaming da Strata. Inoltra subito ragionamento/testo/tool call del client; trattiene le
        chiamate recall. -> risposta non-stream ricostruita (+ _sent_content/_sent_reasoning).

        0.3.32: `state["off"]` = modalità `off`, passaggio trasparente (niente trattenute, niente intercettazioni).
        Dalla prima chiamata trattenuta in poi le chiamate del client ancora da iniziare non si inoltrano a pezzi:
        escono intere a fine flusso, in ordine di indice del motore, così l'ordine di consegna coincide con quello
        del motore anche su Messages e Responses (dove l'indice del blocco si assegna all'arrivo)."""
        if state is None:
            state = {"sent_role": False, "client_calls": 0, "final": False}
        off = bool(state.get("off"))
        call = self.up.chat_stream(body)
        content, reasoning = [], []
        # Hold only a possible native wrapper at the start of a closed-search answer.
        # Once ordinary prose is known it streams normally; quoted examples are not calls.
        held_content = ""
        holding_content = bool(state.get("final"))
        mf = _TwinDeltaOrder() if state.get("twin_strip") else None
        sent_c, sent_r = [], []
        # 0.3.39 uncertainty alarm. `probs`: the token probabilities of this round, in order — read ONLY when
        # the proxy itself asked for them (`twin_probs`), so with the feature off this loop behaves exactly
        # as it did before. `hold`: the text of a round that the alarm could still replace is NOT forwarded,
        # so no character the client receives is ever contradicted; a FINAL round is never held (there is no
        # room to inject anything, and its native-wrapper check needs the ordinary path). `watch`: cut the
        # generation at the first locally suspect factual token (twin_uncertain_abort).
        probs: list = []
        saw_probs = False  # capability metadata can exist on a channel we deliberately do not analyze
        want_probs = bool(state.get("twin_probs")) and not off
        hold = bool(state.get("twin_hold")) and not state.get("final")
        held_c, held_r = [], []
        # A future client call cannot be predicted from a text prefix. Drain tool-capable rounds so an
        # early abort cannot silently erase a later call; only text-only rounds may be cut early.
        internal = state.get("internal", (RECALL_NAME, LEGACY_RECALL_NAME))
        # A usable legacy `functions` catalog is a client tool catalog too: this tree still returns
        # `message.function_call` for it, so a round that could produce one must not be cut (C3).
        client_tools = body.get("tool_choice") != "none" and (
            any((t.get("function") or {}).get("name") not in internal for t in body.get("tools") or [])
            or bool(body.get("functions")))
        watch = state.get("twin_watch") if hold and not client_tools and not state.get("twin_last") else None
        # the output allowance the engine will really honour this round: 0 = not known (P7)
        out_max = int(state.get("twin_out_max") or 0) if watch else 0
        aborted = False
        calls: dict[int, dict] = {}      # indice upstream -> {id, name, args, mine, cidx}
        holding = False                  # dalla prima trattenuta: le chiamate nuove del client si bufferizzano
        finish, usage, timings, meta = None, None, None, {}
        upstream_broken = ""             # the ENGINE's connection failed mid-generation (not the client)
        last_ka = time.monotonic()

        def mark_sent(delta):
            """What the client REALLY received: recorded where the delta is emitted, never before.

            The mark queue holds a delta back until it can decide whether it is the beginning of a marker,
            and the retry gate reads these three records to know whether anything was published. Counting
            a queued delta as delivered vetoed a retry with a 502 on a round the client had seen nothing of
            (fourth review, P4).
            """
            if delta.get("content"):
                sent_c.append(delta["content"])
            if delta.get("reasoning_content"):
                sent_r.append(delta["reasoning_content"])
            for tc in delta.get("tool_calls") or ():
                if isinstance(tc, dict):
                    for c in calls.values():
                        if c.get("cidx") == tc.get("index"):
                            c["sent"] = True

        def flush_held():
            """Publish what the hold kept back and stop holding (a client tool call is already committed)."""
            for key, buf in (("reasoning_content", held_r), ("content", held_c)):
                text = "".join(buf)
                del buf[:]
                if not text:
                    continue
                # The stream goes ON after this, so the deltas go through the mark queue: it holds back
                # anything that could still be the beginning of a marker, and it keeps the source order
                # between the reasoning and the text channel. `strip_marks` would publish an incomplete
                # `<|pi` and the rest would arrive separately, reassembling the marker at the client.
                ready = mf.feed({key: text}) if mf is not None else [{key: text}]
                for delta in ready:
                    self._emit_delta(emit, state, meta, delta)
                    mark_sent(delta)

        try:
            it = iter(call)
            while True:
                try:
                    ch = next(it)
                except StopIteration:
                    break
                except (OSError, http.client.HTTPException) as e:
                    # The ENGINE's connection broke (a reset, a timeout, a half-read chunked body), which
                    # is not the client going away: the generation is incomplete and must go through the
                    # same committed-output and retry checks as any other incomplete round (second review,
                    # functional HIGH). With the alarm off the exception is re-raised UNTOUCHED, so the
                    # outer handlers translate exactly what they translated in the release: catching it
                    # here and calling it a client disconnect changed the off path for a timeout and for
                    # `IncompleteRead`, which never were `ConnectionError` (third review, BLOCKER).
                    if not state.get("twin_integrity"):
                        raise
                    upstream_broken = type(e).__name__
                    self.journal.log("twin_uncertain_upstream_cut", conv=state.get("conv"),
                                     error=str(e)[:200], kind=upstream_broken,
                                     note="the engine's stream ended with a connection failure: the round "
                                          "is treated as incomplete, never published as a success")
                    break
                if not meta:
                    meta = {k: ch.get(k) for k in ("id", "created", "model")}
                if ch.get("usage"):
                    usage = ch["usage"]
                if ch.get("timings"):
                    timings = ch["timings"]
                choice = (ch.get("choices") or [None])[0]
                if not choice:
                    continue
                d = choice.get("delta") or {}
                out = {}
                # Probability metadata attached to a reasoning delta is private, even if its text happens
                # to equal the public answer. Mixed-channel chunks are ambiguous and cannot drive act.
                # EVERY supported reasoning alias counts as private here, not just `reasoning_content`:
                # vLLM attaches `delta.reasoning` and `logprobs` to the same choice, and a private token
                # cut a healthy public answer before any public content existed (fourth review, C2).
                raw_probs = (uncertain.read_probs(choice) or uncertain.read_probs(ch)) if want_probs else []
                saw_probs = saw_probs or bool(raw_probs)
                new_probs = raw_probs if not any(k in d for k in REASONING_KEYS) else []
                if new_probs:
                    probs.extend(new_probs)
                if d.get("reasoning_content"):
                    reasoning.append(d["reasoning_content"])
                    if hold:
                        held_r.append(d["reasoning_content"])
                    else:
                        # NOT counted as sent here: the mark queue may still be holding this delta back,
                        # and recording it as delivered made the integrity gate refuse a retry with a 502
                        # although the client had seen nothing (fourth review, P4). `sent_r` is appended
                        # where the delta is really emitted, exactly like `sent_c`.
                        out["reasoning_content"] = d["reasoning_content"]
                if d.get("content"):
                    content.append(d["content"])
                    public = d["content"]
                    if hold:
                        held_c.append(public)
                        public = ""
                    elif holding_content:
                        held_content += public
                        prefix = held_content.lstrip()
                        if "<tool_call>".startswith(prefix) or prefix.startswith("<tool_call>"):
                            public = ""
                        else:
                            public, held_content, holding_content = held_content, "", False
                    if public:
                        out["content"] = public
                fwd_calls = []
                for tc in d.get("tool_calls") or []:
                    i = tc.get("index", 0)
                    f = tc.get("function") or {}
                    c = calls.get(i)
                    if c is None:
                        name = f.get("name") or ""
                        c = calls[i] = {"id": tc.get("id"), "name": name, "args": "", "cidx": None,
                                        "mine": not off and name in state.get(
                                            "internal", (RECALL_NAME, LEGACY_RECALL_NAME)),
                                        "held": not off and self.cfg.receipt_guard and is_guarded(name)}
                        # A round that is making a call must not be cut half way: a call the client ends up
                        # receiving would then be regenerated, and the client would have it twice.
                        watch = None
                        if c["held"]:
                            holding = True
                        elif not c["mine"] and not holding:
                            if hold:
                                # a call the client is about to receive cannot be taken back: publish what
                                # was held, in order, and give up the hold (and the intervention) for this round
                                flush_held()
                                hold = False
                            c["cidx"] = state["client_calls"]
                            state["client_calls"] += 1
                            # allocated, NOT yet delivered: the mark queue can still be holding the delta
                            # that carries it, and a round nothing was published from must stay redoable
                            # (fourth review, P4). `_emit_delta` below is what marks it sent.
                            c["sent"] = False
                    c["args"] += f.get("arguments") or ""
                    if c["cidx"] is not None:   # già iniziata verso il client: continua a pezzi
                        x = {"index": c["cidx"], "function": {"arguments": f.get("arguments") or ""}}
                        if tc.get("id"):
                            x["id"] = tc["id"]
                            x["type"] = "function"
                        if f.get("name"):
                            x["function"]["name"] = f["name"]
                        fwd_calls.append(x)
                if fwd_calls:
                    out["tool_calls"] = fwd_calls
                ready = mf.feed(out) if mf is not None and out else [out] if out else []
                if ready:
                    for delta in ready:
                        self._emit_delta(emit, state, meta, delta)
                        mark_sent(delta)
                    last_ka = time.monotonic()
                elif time.monotonic() - last_ka > 2.0:
                    emit(None)   # keep-alive (e verifica che il client ci sia ancora)
                    last_ka = time.monotonic()
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
                if watch and new_probs and finish is None and d.get("content") \
                        and not (out_max and len(probs) >= out_max) \
                        and not self._inside_mark("".join(content)) \
                        and uncertain.suspect(new_probs, watch[0], watch[1]):
                    # twin_uncertain_abort: closing the call is what tells the engine to stop generating.
                    # Only while the engine is still generating: a suspect token that arrives in the SAME
                    # delta as the finish reason (a one-token `length` limit does exactly this on local
                    # vLLM) belongs to an answer the engine has already completed, and cutting there threw
                    # a complete answer away for nothing (third review, declared limit reopened).
                    #
                    # Three more conditions, all from the fourth review. The token must carry PUBLIC
                    # content: stock llama.cpp sends a partial update before it checks the generation
                    # limit, and vLLM attaches probabilities to a private reasoning delta, so a token with
                    # no public text of its own is not attributable public content (C2, P7). The known
                    # output allowance must not be spent: once it is, the engine has finished and the
                    # terminal chunk is on its way separately — there is nothing left to intervene on, so
                    # the event is drained instead (P7). And the text must not be inside an unclosed
                    # protocol marker: that is syntax the proxy consumes, not published prose (C4).
                    aborted = True
                    break
        except (ClientGone, ConnectionError):   # ConnectionError: also ConnectionAbortedError (Windows)
            call.close()
            raise ClientGone()
        finally:
            call.close()
        # Check completion before releasing guarded calls or held text. Otherwise an EOF can commit a
        # half-built call, or a later capability downgrade can publish an incomplete retry as success.
        truncated = bool(state.get("twin_integrity") and finish is None and not aborted)
        aborted = aborted or truncated
        # A standalone internal call is not a public answer. Do not leak it before
        # the managed loop can emit its explicit failure notice. Mixed client calls
        # keep their content and protocol unchanged.
        client_calls = any(not c["mine"] for c in calls.values())
        if held_content and aborted:
            # 0.3.39, third review (functional HIGH 5): a round that is going to be generated again must
            # not publish what the wrapper detector was still holding. Releasing it made the integrity
            # gate see "content already delivered to the client" and refuse the retry with a 502, losing
            # a round that had its whole redo allowance intact.
            self.journal.log("twin_uncertain_held_dropped", chars=len(held_content), truncated=truncated,
                             note="the generation is incomplete: the text the native-wrapper detector "
                                  "was holding is discarded, not published, so the same round can be "
                                  "generated again")
            held_content = ""
        if held_content and (client_calls or not internal_call_text(
                held_content, state.get("internal", (RECALL_NAME, LEGACY_RECALL_NAME)))):
            ready = mf.feed({"content": held_content}) if mf is not None else [{"content": held_content}]
            for delta in ready:
                self._emit_delta(emit, state, meta, delta)
                mark_sent(delta)
        # Chiamate trattenute dalla guardia (solo se pulite) e chiamate del client bufferizzate perché
        # arrivate dopo una trattenuta: inoltrate intere, in ordine di indice del motore (i buchi di indice
        # non contano, l'ordine sì), così il client le riceve nell'ordine in cui il modello le ha emesse.
        #
        # 0.3.39: una generazione TAGLIATA (twin_uncertain_abort) viene buttata dal cancello dell'allarme,
        # quindi le sue chiamate non si inoltrano: il client le riceverebbe e poi le riceverebbe di nuovo
        # dalla rigenerazione. Se invece la generazione è intera e una chiamata del client esce, il testo
        # trattenuto si pubblica PRIMA, nell'ordine giusto, e la trattenuta finisce qui.
        pending_client = [c for _, c in sorted(calls.items())
                          if not c["mine"] and c["cidx"] is None
                          and not (c["held"] and receipt_contaminated(c["name"], c["args"]))]
        if aborted:
            pending_client = []
        elif pending_client and hold:
            flush_held()
            hold = False
        if mf is not None and not hold and not aborted:
            # A guarded call may have released the hold just above: flush AFTER that release, and BEFORE
            # the buffered client calls, so unresolved literal text keeps its place in the stream.
            for delta in mf.flush():
                self._emit_delta(emit, state, meta, delta)
                mark_sent(delta)
        for c in pending_client:
            c["cidx"] = state["client_calls"]
            state["client_calls"] += 1
            c["sent"] = True
            self._emit_delta(emit, state, meta, {"tool_calls": [
                {"index": c["cidx"], "id": c["id"], "type": "function",
                 "function": {"name": c["name"], "arguments": c["args"]}}]})
        if aborted:
            # A round nothing was published from must stay redoable: an index allocated for a call the
            # mark queue never delivered is given back, so the next generation numbers its calls from the
            # same place and the integrity gate does not see a delivery that never happened (P4).
            give_back = [c for c in calls.values() if c["cidx"] is not None and not c.get("sent")]
            if give_back:
                state["client_calls"] = max(0, int(state["client_calls"]) - len(give_back))
                for c in give_back:
                    c["cidx"] = None
        msg = {"role": "assistant", "content": "".join(content)}
        if reasoning:
            msg["reasoning_content"] = "".join(reasoning)
        tcs = [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["args"]}}
               for _, c in sorted(calls.items())]
        if tcs:
            msg["tool_calls"] = tcs
        out = {**meta, "object": "chat.completion",
               "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
               "usage": usage or {}, "timings": timings or {},
               "_sent_content": "".join(sent_c), "_sent_reasoning": "".join(sent_r)}
        if saw_probs:
            out["_twin_prob_metadata"] = True
        if probs:
            out["_twin_probs"] = probs
        if aborted:
            out["_twin_aborted"] = True
            if truncated:
                out["_twin_truncated"] = True
                out["_twin_delivered_calls"] = any(c.get("sent") for c in calls.values())
        if hold and (held_c or held_r):
            # still held: the managed loop either drops it (an intervention) or publishes it (_publish_held)
            out["_twin_held"] = {"content": "".join(held_c), "reasoning_content": "".join(held_r)}
        return out

    # ---------- strumenti su richiesta (paging.py) ----------
    def _internal_names(self, p, phys) -> set:
        """Nomi di chiamata gestiti dal proxy in questo giro: recall, tools (e i loro alias storici) e (con tools_paging) gli
        strumenti del catalogo NON ancora caricati nel prompt fisico (la chiamata non va al client: il proxy
        risponde con la definizione e chiede di ripetere la chiamata)."""
        names = set(p.recall_aliases)
        if p.catalog:
            names |= set(p.tools_aliases)
            names |= set(p.catalog) - self.mgr.pager.loaded_in(phys)
        return names

    def _tools_call(self, p, phys, name, args, rnd) -> str:
        pager = self.mgr.pager
        loaded = pager.loaded_in(phys)
        try:
            a = json.loads(args) if isinstance(args, str) and args.strip() else (args or {})
        except ValueError:
            a = {"query": str(args)}
        a = a if isinstance(a, dict) else {"query": str(a)}
        if name in p.tools_aliases:
            q = str(a.get("query") or "")
            names = pager.search(p.catalog, q, a.get("names"), limit=self.cfg.tools_load_max)
            out = pager.result(p.catalog, names, loaded, q, name=p.tools_name, lang=p.lang)
            self.journal.log("tools_search", conv=p.conv, round=rnd, query=q, names_asked=a.get("names"),
                             found=names, loaded_new=[n for n in names if n not in loaded],
                             tokens=self.tc.count(out))
            return out
        # chiamata diretta a uno strumento del catalogo non caricato: definizione + richiesta di ripetere
        if p.lang == "it":
            note = ("La chiamata a %s NON è stata eseguita: la sua definizione non era ancora caricata. Eccola: "
                    "ripeti la chiamata con i parametri corretti." % name)
        else:
            note = ("The call to %s was NOT executed: its definition was not loaded yet. Here it is: "
                    "repeat the call with the correct parameters." % name)
        out = pager.result(p.catalog, [name], loaded, name, note, name=p.tools_name, lang=p.lang)
        self.journal.log("tool_not_loaded", conv=p.conv, round=rnd, name=name, args=str(args)[:500],
                         tokens=self.tc.count(out))
        return out

    # ---------- giornale recall: uso dei pezzi ----------
    # ---------- pin / usa e getta dalla dashboard ----------
    @managed
    def marks(self, conv: str) -> dict:
        pins = [{"id": i, "index": x, "text": t, "created": c, "active": bool(a)}
                for i, x, t, c, a in self.store.pins(conv, active_only=False)]
        users = {i: c for i, c in self.store.user_messages(conv)}
        drops = [{"index": i, "text": (users.get(i) or "")[:300]} for i in sorted(self.store.drops(conv))]
        used = sum(self.tc.count(p["text"]) for p in pins if p["active"])
        return {"conversation_id": conv, "pins": pins, "drops": drops, "pins_tokens": used,
                "users": [{"index": i, "text": (c or "")[:240]} for i, c in sorted(users.items())][-200:],
                "pins_max_tokens": self.cfg.pins_max_tokens, "over_limit": used > self.cfg.pins_max_tokens}

    @managed
    def mark_action(self, d: dict):
        """{"conv", "action": pin|unpin|update_pin|drop|undrop, "index"?, "id"?, "text"?}.
        pin su un messaggio qualsiasi: testo dato oppure il testo archiviato del messaggio.
        drop su un messaggio qualsiasi: vale per lo scambio che lo contiene (dal messaggio utente precedente)."""
        conv, act = d["conv"], d["action"]
        if act == "pin":
            idx = int(d["index"])
            text = (d.get("text") or "").strip()
            if not text:
                users = dict(self.store.user_messages(conv))
                text = (users.get(idx) or "").strip()
            if not text:
                return 400, {"error": {"message": "missing pin text"}}
            pid = self.store.add_pin(conv, idx, text)
            self.journal.log("pin", conv=conv, id=pid, index=idx, source="dashboard", text=text,
                             tokens=self.tc.count(text))
            return 200, {"ok": True, "id": pid, **self.marks(conv)}
        if act in ("unpin", "update_pin"):
            pid = int(d["id"])
            ok = self.store.update_pin(pid, text=d.get("text") if act == "update_pin" else None,
                                       active=False if act == "unpin" else None, conv=conv)
            self.journal.log(act, conv=conv, id=pid, source="dashboard")
            return (200 if ok else 404), {"ok": ok, **self.marks(conv)}
        if act in ("drop", "undrop"):
            idx = int(d["index"])
            users = sorted(i for i, _ in self.store.user_messages(conv) if i <= idx)
            if not users:
                return 400, {"error": {"message": "no user message before index %d" % idx}}
            u = users[-1]
            if act == "drop":
                self.store.add_drop(conv, u)
            else:
                self.store.del_drop(conv, u)
            self.journal.log("drop_mark" if act == "drop" else "drop_unmark", conv=conv, index=u, source="dashboard")
            return 200, {"ok": True, "index": u, **self.marks(conv)}
        return 400, {"error": {"message": "azione sconosciuta %r" % act}}

    def _recall_use(self, conv, rid_req, recall_logs, final_msg):
        """Euristica economica: identificatori/numeri dei pezzi restituiti che ricompaiono nella risposta finale
        (testo, ragionamento, argomenti delle chiamate). Base per un futuro selettore addestrato."""
        try:
            ans = " ".join([final_msg.get("content") or "", final_msg.get("reasoning_content") or ""] +
                           [(c.get("function") or {}).get("arguments") or "" for c in final_msg.get("tool_calls") or []])
            ans_ids = set(IDENT.findall(ans))
            for rec, out in recall_logs:
                q = set(IDENT.findall(str(rec.get("args") or ""))) | set(IDENT.findall(rec.get("last_user") or ""))
                got = set(IDENT.findall(out)) - q
                hit = sorted(got & ans_ids)
                self.journal.log("recall_use", conv=conv, req=rid_req, round=rec.get("round"),
                                 results=[r.get("rid") for r in rec.get("results") or []],
                                 used=bool(hit), overlap=len(hit), sample=hit[:15])
        except Exception as e:  # noqa: BLE001
            self.journal.log("recall_use_error", error=repr(e)[:200])

    def _live(self, p, phys, rnd, body, resp=None):
        """live_dump: scrive in modo atomico data_dir/live/last_request.json col prompt fisico appena inviato a
        Strata e, a risposta arrivata, la risposta (prima: response.done=false). Solo file locale, mai via rete."""
        if not (self.cfg.live_dump and self.cfg.data_dir):
            return
        try:
            d = os.path.join(self.cfg.data_dir, "live")
            os.makedirs(d, exist_ok=True)
            r = {"done": False}
            if resp is not None:
                ch = (resp.get("choices") or [{}])[0]
                m, u = ch.get("message") or {}, resp.get("usage") or {}
                r = {"done": True, "finish_reason": ch.get("finish_reason"), "content": redact_text(m.get("content")),
                     "reasoning_content": redact_text(m.get("reasoning_content")),
                     "tool_calls": redact_text(m.get("tool_calls")),
                     "completion_tokens": u.get("completion_tokens"), "prompt_tokens": u.get("prompt_tokens"),
                     "cached_tokens": (u.get("prompt_tokens_details") or {}).get("cached_tokens"),
                     "prompt_read": (resp.get("timings") or {}).get("prompt_n")}
            rec = {"ts": round(time.time(), 3), "conv": p.conv, "seg": p.seg, "round": rnd,
               "messages": redact_images(phys),
                   "n_messages": len(phys), "tools": [(t.get("function") or {}).get("name") for t in p.tools or []],
                   "est_tokens": p.est_tokens, "virtual_tokens": p.virtual_tokens, "masked": p.masked,
                   "masked_tokens": p.masked_tokens, "events": [e.get("event") for e in p.events],
                   "max_tokens": body.get("max_tokens") or body.get("max_completion_tokens"),
                   "prompt_tokens": r.get("prompt_tokens"), "response": r}
            tmp = os.path.join(d, ".last_request.%d.tmp" % threading.get_ident())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False)
            compat.replace(tmp, os.path.join(d, "last_request.json"))
        except (OSError, TypeError, ValueError) as e:  # l'osservabilità non deve mai rompere la richiesta
            self.journal.log("live_dump_error", error=repr(e)[:300])

    def _log_request(self, kind, p, resp, t0, rnd, nmsg):
        u = resp.get("usage") or {}
        tm = resp.get("timings") or {}
        est = p.est_tokens if p else None
        real = u.get("prompt_tokens")
        tw = getattr(self.up, "truncwatch", None)
        # How many pictures this request's physical prompt carried (never journalled when zero, so
        # text-only traffic keeps byte-identical journal lines).
        pics = count_images(p.messages) if (p and rnd == 0) else 0
        if p and rnd == 0 and real and not pics and not (tw is not None and tw.cut(est, real)):
            # 0.3.8: a prompt cut by the engine is not a calibration sample (it would teach a ratio of 0.2-0.5)
            # neither is a prompt with pictures: its engine count holds the vision tokens the estimate
            # replaced with cfg.image_tokens, so the ratio would teach the wrong scale to every later text request.
            self.tc.calibrate(p.est_tokens, real)
        inv = (p.invalidated or {}) if p and rnd == 0 else {}
        self.journal.log("request", mode=kind, conv=p.conv if p else None, round=rnd, messages=nmsg,
                         prompt_tokens=real, est_tokens=est,
                         virtual_tokens=p.virtual_tokens if p else None, seg=p.seg if p else None,
                         reused=(u.get("prompt_tokens_details") or {}).get("cached_tokens"),
                         prompt_read=tm.get("prompt_n"), prompt_ms=tm.get("prompt_ms"),
                         completion_tokens=u.get("completion_tokens"), ms=round((time.time() - t0) * 1000),
                         finish=resp["choices"][0].get("finish_reason"),
                         invalidated_suffix_tokens=inv.get("tokens", 0) if p else None,
                         invalidated_cause=inv.get("cause") if p else None,
                         **({"images": pics} if pics else {}))
        if p and rnd == 0 and any(e.get("event") == "mask" for e in p.events or []):
            # 0.3.3, measure only: after a mask, prefix the proxy expected the engine to reuse vs what it reused
            # (hybrid engines restart from the live session or the longest checkpoint that is a prefix)
            real_reused = (u.get("prompt_tokens_details") or {}).get("cached_tokens")
            if real_reused is None:
                real_reused = tm.get("cache_n")
            exp = inv.get("expected_reused")
            self.journal.log("mask_reuse", conv=p.conv, seg=p.seg, first_diff=inv.get("first_diff"),
                             expected_reused=exp, real_reused=real_reused, prompt_tokens=real,
                             gap=(exp - real_reused) if exp is not None and real_reused is not None else None)


def _short(a) -> str:
    try:
        d = json.loads(a) if isinstance(a, str) else (a or {})
        s = d.get("id") or d.get("query") or ""
    except (ValueError, AttributeError):
        s = str(a)
    s = str(s).replace("\n", " ")
    return repr(s[:60])


def _err_body(e: UpstreamError) -> dict:
    try:
        return json.loads(e.body)
    except ValueError:
        return {"error": {"message": str(e), "code": e.status}}


def sse_from_response(r: dict):
    """Risposta completa in chunk SSE OpenAI (usato solo se lo streaming vero non è disponibile)."""
    base = {"id": r.get("id") or "chatcmpl-" + uuid.uuid4().hex, "object": "chat.completion.chunk",
            "created": r.get("created") or int(time.time()), "model": r.get("model")}
    msg = r["choices"][0]["message"]

    def chunk(delta, finish=None, **extra):
        return {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}

    yield chunk({"role": "assistant"})
    if msg.get("reasoning_content"):
        yield chunk({"reasoning_content": msg["reasoning_content"]})
    if msg.get("content"):
        yield chunk({"content": msg["content"]})
    for i, c in enumerate(msg.get("tool_calls") or []):
        yield chunk({"tool_calls": [{"index": i, "id": c.get("id"), "type": "function",
                                     "function": c.get("function")}]})
    extra = {"usage": r.get("usage")}
    for k in ("timings", "strata_context"):
        if r.get(k) is not None:
            extra[k] = r[k]
    yield chunk({}, r["choices"][0].get("finish_reason"), **extra)


def is_loopback(host: str) -> bool:
    """Admin endpoints accept only this machine. Without `--client-key-file` the proxy has no client
    authentication (see #28: 0.0.0.0)."""
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return (mapped or ip).is_loopback


def authorized(headers, key: str) -> bool:
    """Does the request carry `key`? An empty `key` means the proxy is open (the default: bound to 127.0.0.1).
    Accepts the bearer token of the OpenAI SDKs and the `x-api-key` of the Anthropic ones."""
    if not key:
        return True
    auth = headers.get("Authorization", "").encode()
    if auth[:7].lower() == b"bearer " and hmac.compare_digest(auth[7:].strip(), key.encode()):
        return True
    return hmac.compare_digest(headers.get("x-api-key", "").strip().encode(), key.encode())


def make_handler(proxy: Proxy, client_key: str = ""):
    def admitted(fn):
        def call(handler):
            try:
                with proxy.lifecycle.operation():
                    return fn(handler)
            except StoppingError:
                # Do not keep a connection aligned after refusing an unread body.
                handler.close_connection = True
                return handler._send(503, STOP_BODY, headers={"Connection": "close"})
        return call

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *a):  # meno rumore
            pass

        def _refused(self) -> bool:
            """401 when the proxy is behind a key and the request does not carry it."""
            if authorized(self.headers, client_key):
                return False
            self._send(401, {"error": {"message": "missing or invalid API key",
                                       "type": "authentication_error"}})
            return True

        def _send(self, status, obj, headers=None, raw=None, ctype="application/json"):
            data = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
                proxy.journal.log("client_disconnected", status=status)

        def _passthrough(self, method, body=None):
            st, hdr, data = proxy.up.raw(method, self.path, body)
            self._send(st, None, raw=data, ctype=hdr.get("Content-Type", "application/json"))

        @admitted
        def do_GET(self):
            if self._refused():
                return
            parts = self.path.split("?")[0].strip("/").split("/")
            if parts[:3] == ["v1", "strata", "archive"] and len(parts) == 4:
                store = proxy.store_for(rid=parts[3]) if hasattr(proxy, "store_for") else proxy.store
                r = store.get(parts[3])
                if not r:
                    return self._send(404, {"error": {"message": "id not found"}})
                return self._send(200, dict(zip(("rid", "conv", "idx", "role", "name", "content", "tokens"), r)))
            if parts[:3] == ["v1", "strata", "conversations"] and len(parts) == 4:
                c = parts[3]
                store = proxy.store_for(conv=c) if hasattr(proxy, "store_for") else proxy.store
                segs = [{"seg": s, "cut_index": ci, "kind": k, "notes": n}
                        for s, ci, _, n, k in store.segments(c)]
                return self._send(200, {"conversation_id": c, **store.stats(c), "segment_list": segs})
            if parts[:3] == ["v1", "strata", "journal"]:
                return self._send(200, {"events": proxy.journal.mem[-200:]})
            if parts == ["v1", "strata", "saved-state"]:
                return self._send(200, proxy.saved_state_view())
            if parts[:3] == ["v1", "strata", "engine"] or parts[:2] == ["v1", "engine"] and len(parts) == 2:
                eng = getattr(proxy, "engine", None) or getattr(proxy.up, "engine", None)
                return self._send(200, eng.summary() if eng else {"kind": "strata", "detected": False})
            if parts == ["health"]:
                return self._health()
            if parts[:3] == ["v1", "strata", "marks"] and len(parts) == 4:
                return self._send(200, proxy.marks(parts[3]))
            return self._passthrough("GET")

        def _health(self):
            """Proxy health + the engine's /health (llama-server: 503 while loading the model). 200 only when the
            engine answers 200 (or has no /health but serves /v1/models)."""
            from . import __version__
            eng = getattr(proxy, "engine", None) or getattr(proxy.up, "engine", None)
            up = {}
            try:
                st, _, data = proxy.up.raw("GET", "/health")
                if st == 404:
                    st, _, _ = proxy.up.raw("GET", "/v1/models")
                    data = b""
                try:
                    up = json.loads(data) if data else {}
                except ValueError:
                    up = {"raw": data[:200].decode("utf-8", "replace")}
                up = up if isinstance(up, dict) else {"raw": up}
                up["http_status"] = st
            except Exception as e:  # noqa: BLE001
                st, up = 0, {"error": repr(e)[:200]}
            status = "ok" if st == 200 else "loading" if st == 503 else "engine_unreachable" if st == 0 else "error"
            return self._send(200 if status == "ok" else 503, {
                "status": status, "service": "mnemonic-proxy", "version": __version__,
                "engine": eng.kind if eng else "strata", "upstream": up})

        @admitted
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""   # drained before the 401, so keep-alive stays aligned
            if self._refused():
                return
            path = self.path.split("?")[0].rstrip("/")
            if path.startswith("/v1/strata/marks"):
                try:
                    st, out = proxy.mark_action(json.loads(body or b"{}"))
                except (ValueError, KeyError, TypeError) as e:
                    st, out = 400, {"error": {"message": "invalid request: %s" % e}}
                return self._send(st, out)
            if path == "/v1/strata/saved-state/reset":
                if not is_loopback(self.client_address[0]):      # module lookup at call time (patched in tests)
                    return self._send(403, {"error": {"message": "saved-state reset is accepted only from this machine"}})
                try:
                    data = json.loads(body or b"{}")
                    if not isinstance(data, dict):
                        raise ValueError("body must be a JSON object")
                    out = proxy.saved_state_reset(data.get("model"))
                except ValueError as e:
                    return self._send(400, {"error": {"message": "invalid request: %s" % e}})
                return self._send(200, out)
            if hasattr(proxy, "resolve") and path in (
                    "/v1/chat/completions", "/chat/completions", "/v1/messages", "/messages",
                    "/v1/messages/count_tokens", "/messages/count_tokens", "/v1/responses", "/responses"):
                # Validate before any API adapter commits SSE HTTP 200 headers.
                from .profiles import ProfileError, _error
                try:
                    incoming = json.loads(body or b"{}")
                    if not isinstance(incoming, dict):
                        raise ValueError("expected a JSON object")
                    model, _, _ = proxy.resolve(incoming.get("model"))
                    incoming["model"] = model
                    body = json.dumps(incoming, ensure_ascii=False).encode("utf-8")
                except ProfileError as e:
                    status, error, _ = _error(e)
                    return self._send(status, error)
                except (ValueError, TypeError) as e:
                    return self._send(400, {"error": {"message": "invalid JSON request: %s" % e}})
            if path in ("/v1/messages", "/v1/messages/count_tokens", "/messages", "/messages/count_tokens"):
                from . import api_anthropic
                return api_anthropic.handle(self, proxy, path, body)
            if path in ("/v1/responses", "/responses"):
                from . import api_responses
                return api_responses.handle(self, proxy, path, body)
            if path not in ("/v1/chat/completions", "/chat/completions"):
                return self._passthrough("POST", body)
            try:
                req = json.loads(body or b"{}")
            except ValueError:
                return self._send(400, {"error": {"message": "invalid JSON"}})
            hint = self.headers.get("X-Strata-Conversation") or req.get("prompt_cache_key")
            twin = self.headers.get(twinp.HEADER)
            try:
                # Twin protocol v1: the documented refusal is 400, decided before any header is committed.
                proxy.twin_precheck(req, hint, twin)
            except TwinRefused as e:
                return self._send(400, {"error": {"message": str(e), "code": 400}})
            if not req.get("stream"):
                try:
                    st, resp, hdr = proxy.chat(req, hint, twin=twin)
                except TwinRefused as e:
                    return self._send(400, {"error": {"message": str(e), "code": 400}})
                except Exception as e:  # noqa: BLE001
                    proxy.journal.log("proxy_error", error=repr(e)[:500])
                    return self._send(500, {"error": {"message": "proxy: %r" % e}})
                return self._send(st, resp, hdr)
            return self._stream(req, hint, twin)

        def _stream(self, req, hint, twin=None):
            """Header SSE subito, poi i chunk man mano che arrivano da Strata. Gli errori dopo l'header viaggiano
            come evento SSE {"error": ...} (l'SDK OpenAI li solleva come APIError)."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            wlock = threading.Lock()

            def emit(obj):
                try:
                    with wlock:
                        if obj is None:
                            self.wfile.write(b": keep-alive\n\n")
                        elif isinstance(obj, str):
                            self.wfile.write(b": " + obj.encode("utf-8") + b"\n\n")
                        else:
                            self.wfile.write(b"data: " + json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    raise ClientGone()

            try:
                st, resp, _ = proxy.chat(req, hint, emit=emit, twin=twin)
                if st != 200:
                    emit({"error": {"message": json.dumps(resp, ensure_ascii=False)[:2000], "code": st}})
                emit_done = b"data: [DONE]\n\n"
                with wlock:
                    self.wfile.write(emit_done)
                    self.wfile.flush()
            except ClientGone:
                pass
            except ConnectionError:   # BrokenPipe, ConnectionReset, ConnectionAborted (Windows)
                proxy.journal.log("client_disconnect", where="done")
            except Exception as e:  # noqa: BLE001
                proxy.journal.log("proxy_error", error=repr(e)[:500])
                try:
                    emit({"error": {"message": "proxy: %r" % e, "code": 500}})
                    with wlock:
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                except ClientGone:
                    pass

    return H


SUBCOMMANDS = """subcommands:
  mnemonic-proxy demo     offline demo (no model, no GPU): archive, masking, recall -> PASS/FAIL
  mnemonic-proxy check    is this setup ready? same options as the server, plus --json and --live
  mnemonic-proxy forget   offline deletion of one conversation; --list or --conv ID [--dry-run]
"""


def build_parser(prog="mnemonic-proxy", description=None):
    """Server options; `check` uses the same ones, so it reads the configuration the server would run with."""
    from . import __version__
    ap = argparse.ArgumentParser(
        prog=prog, epilog=SUBCOMMANDS if prog == "mnemonic-proxy" else None,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=description or (
            "Mnemonic Proxy %s: transparent proxy that lets local coding agents work for hours "
            "(verbatim archive, structured recall, segments with handoff notes, saved engine state)." % __version__))
    ap.add_argument("--upstream", default="http://127.0.0.1:8095",
                    help="base URL of the inference engine (Strata, llama-server, any OpenAI-compatible server)")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1, local only)")
    ap.add_argument("--port", type=int, default=8096, help="listen port (default: 8096)")
    ap.add_argument("--data", default="./data", help="data folder: archive.sqlite, journal.jsonl (default: ./data)")
    ap.add_argument("--mode", choices=["tools", "off"], default="tools",
                    help="tools = managed context (default); off = plain pass-through")
    ap.add_argument("--config", help="JSON file with Config fields (window, thresholds, feature flags)")
    ap.add_argument("--tokenizer", help="HF tokenizer.json for exact token counts (optional; default chars/3.5)")
    ap.add_argument("--api-key", default="", help="API key sent to the upstream engine (optional)")
    ap.add_argument("--api-key-file", help="file holding the key sent to the upstream engine; keeps the secret out "
                                           "of the command line (overrides --api-key)")
    ap.add_argument("--client-key-file", help="file holding the key clients must send; keeps the secret out of the "
                                             "command line and out of the process list. The proxy checks every request "
                                             "against it, so the key can be a different one from --api-key: giving "
                                             "clients the engine key would let them reach the engine directly.")
    ap.add_argument("--engine", choices=["auto", "strata", "llama.cpp", "ds4", "openai"], default=None,
                    help="engine type (default: from the config file, otherwise auto-detected)")
    ap.add_argument("--version", action="version", version="mnemonic-proxy " + __version__)
    return ap


def load_config(a) -> tuple[dict, Config]:
    """-> (fields written in the config file / on the command line, Config). Relative `slot_dir` and
    `kv_archive_dir` are resolved against the current directory, like `--data`."""
    raw_cfg = {}
    if a.config:
        with open(a.config, encoding="utf-8") as f:
            raw_cfg = json.load(f)
        if not isinstance(raw_cfg, dict):
            raise ValueError("%s: expected a JSON object" % a.config)
    if a.engine:
        raw_cfg["engine"] = a.engine
    cfg = Config.from_dict(raw_cfg)
    for k in ("slot_dir", "kv_archive_dir"):
        if getattr(cfg, k):
            setattr(cfg, k, os.path.abspath(os.path.expanduser(getattr(cfg, k))))
    return raw_cfg, cfg


def warn_unknown_config_fields(name, raw_cfg: dict) -> list[str]:
    """One stderr line at startup for config keys the proxy ignores. A misspelled option, or one from another
    version, used to be dropped without a word: the proxy ran with the default and nothing said so. Kept a
    warning, not an error, so existing config files keep starting; `mnemonic-proxy check` reports the same."""
    from . import configkeys
    unknown = configkeys.unknown_fields(raw_cfg)
    if unknown:
        print("[mnemonic-proxy] warning: %s: unknown fields ignored: %s. Check the spelling against %s."
              % (configkeys.safe_text(name), configkeys.describe(unknown), configkeys.WHERE),
              file=sys.stderr, flush=True)
    return unknown


def config_error_line(name, exc) -> str:
    """One line about a `--config` that cannot be read: what is wrong and the three real options.

    0.3.23 (friction A1): the Install block of the README used to pass `--config config.json` without ever
    telling anybody to create it, and the proxy answered with a raw FileNotFoundError traceback. The file is
    optional, so the message has to say so.
    """
    from . import initconfig as examples
    if isinstance(exc, FileNotFoundError):
        return "%s does not exist. %s" % (name, examples.missing_config_fix(name))
    return "%s cannot be read: %s -> fix the JSON file, or drop --config: the proxy works with the defaults" \
        % (name, exc)


def build_init_config_parser():
    """The `init-config` parser: the minimal starting configuration, and the one-click launcher."""
    from . import initconfig as examples
    ap = argparse.ArgumentParser(
        prog="mnemonic-proxy init-config",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Write a MINIMAL config.json for one engine: only what the proxy cannot work out by "
                    "itself, so the automatic configuration stays in charge of the rest. `--full` writes the "
                    "complete documented example instead (from the copy inside the package, no network), "
                    "`--launcher` also writes the one-click starter for this platform. Engines:\n"
                    + "\n".join(examples.list_lines()))
    ap.add_argument("--engine", required=True, choices=list(examples.ENGINES),
                    help="which engine the configuration is for")
    ap.add_argument("--dir", default=".", help="folder to write config.json in (created if missing, default .)")
    ap.add_argument("--force", action="store_true", help="overwrite an existing config.json / launcher")
    ap.add_argument("--name", default="config.json", help="file name to write (default config.json)")
    ap.add_argument("--full", action="store_true",
                    help="write the complete documented example instead of the minimal file (every field "
                         "explicit, which switches the automatic configuration off)")
    ap.add_argument("--slot-dir", default="",
                    help="the engine's --slot-save-path folder, for saved state (%s): the one thing the "
                         "proxy cannot discover" % ", ".join(examples.slot_dir_engines()))
    ap.add_argument("--launcher", action="store_true",
                    help="also write %s (%s off Windows): one click to start the proxy in front of an engine "
                         "that is already running" % (examples.launcher_name("Windows"),
                                                      examples.launcher_name("Linux")))
    ap.add_argument("--upstream", default="http://127.0.0.1:8095",
                    help="--launcher: the engine's address to bake into it (default %(default)s)")
    ap.add_argument("--port", type=int, default=8096,
                    help="--launcher: the port the proxy listens on (default %(default)s)")
    ap.add_argument("--data", default="", help="--launcher: the proxy's data folder (default: data next to it)")
    ap.add_argument("--tokenizer", default="",
                    help="--launcher: the model's tokenizer for an exact token count (left commented out "
                         "when not given)")
    return ap


def init_config_main(argv=None) -> int:
    """`mnemonic-proxy init-config --engine ...`: the config file the README asks for, written for real."""
    from . import initconfig as examples
    a = build_init_config_parser().parse_args(argv)
    slot_dir = a.slot_dir or None
    try:
        target = examples.write_config(a.engine, a.dir, force=a.force, filename=a.name,
                                       full=a.full, slot_dir=slot_dir)
    except FileExistsError as e:
        print("mnemonic-proxy init-config: %s already exists, nothing written (use --force to overwrite)" % e,
              file=sys.stderr, flush=True)
        return 1
    except (OSError, KeyError, ValueError) as e:
        print("mnemonic-proxy init-config: %s" % e, file=sys.stderr, flush=True)
        return 1
    name, why = examples.ENGINES[a.engine]
    if a.full:
        print("wrote %s (%s in full, for %s)" % (target, name, why))
        print("every field is explicit there, so the automatic configuration has nothing left to choose: "
              "delete the lines you do not mean to pin")
        if not slot_dir and examples.has_slot_dir_placeholder(a.engine):
            print("set \"slot_dir\" to the engine's --slot-save-path folder (it is a placeholder in there) or "
                  "remove it: saved state stays off until it is a real folder")
    else:
        print("wrote %s (minimal, for %s)" % (target, why))
        print("%s" % examples.minimal_note(a.engine))
        if not slot_dir and examples.accepts_slot_dir(a.engine):
            print("saved state (optional): re-run with --slot-dir DIR, the engine's --slot-save-path folder")
        print("every field in full: mnemonic-proxy init-config --engine %s --full" % a.engine)
    if a.launcher:
        try:
            started = examples.write_launcher(a.dir, force=a.force, upstream=a.upstream, port=a.port,
                                              data=a.data, config=os.path.abspath(target),
                                              tokenizer=a.tokenizer)
        except FileExistsError as e:
            print("mnemonic-proxy init-config: %s already exists, nothing written (use --force to overwrite)"
                  % e, file=sys.stderr, flush=True)
            return 1
        except OSError as e:
            print("mnemonic-proxy init-config: %s" % e, file=sys.stderr, flush=True)
            return 1
        print("wrote %s: start your engine, then run it (the proxy checks the engine and the port first)"
              % started)
    print("check it with: mnemonic-proxy check --upstream %s --port %d --data %s --config %s"
          % (a.upstream, a.port, a.data or "./data", target))
    return 0


def main(argv=None):
    from . import __version__
    argv = list(sys.argv[1:] if argv is None else argv)
    compat.console_safe()
    if argv and argv[0] == "demo":
        from .demo import main as demo_main
        return demo_main(argv[1:])
    if argv and argv[0] == "check":
        from .check import main as check_main
        return check_main(argv[1:])
    if argv and argv[0] == "forget":
        from .forget import main as forget_main
        raise SystemExit(forget_main(argv[1:]))
    if argv and argv[0] == "init-config":
        raise SystemExit(init_config_main(argv[1:]))
    a = build_parser().parse_args(argv)
    resolve_keys(a)   # reject invalid explicit key files before config, data directory or lock
    try:
        raw_cfg, cfg = load_config(a)
    except (OSError, ValueError) as e:
        # 0.3.23: a --config that is not there is a one-line message with the three real options, never a
        # FileNotFoundError traceback (friction A1 of the "new user" trial).
        raise SystemExit("mnemonic-proxy: %s" % config_error_line(a.config, e)) from None
    warn_unknown_config_fields(a.config, raw_cfg)
    # 0.3.24: where the data folder comes from has to be read BEFORE this start creates it or writes into it
    # (the folder and the journal below are created by this very process): a folder born with the automatic
    # configuration keeps its choices at every restart, an earlier folder keeps how it ran. autoconfig.origin
    # is read-only and never creates the mark.
    from . import autoconfig as _autoconfig
    origin = _autoconfig.origin(a.data)
    os.makedirs(a.data, exist_ok=True)
    from .datalock import DataLock
    try:
        with DataLock(a.data):
            return serve(a, raw_cfg, cfg, origin=origin)
    except ValueError as e:
        raise SystemExit("mnemonic-proxy: %s" % e) from None


def resolve_keys(a):
    """Read the two key files into the keys used at runtime, so the server and `check` see the same ones.
    A missing or empty file is a startup error, never a silently open request."""
    if a.api_key_file is not None:
        a.api_key = read_key_file(a.api_key_file, "--api-key-file")
    a.client_key = read_key_file(a.client_key_file, "--client-key-file")


def read_key_file(path, label):
    """Only None means absent; invalid explicit files never fall back to another key."""
    if path is None:
        return ""
    if path == "":
        raise SystemExit("mnemonic-proxy: %s path is empty" % label)
    try:
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
    except UnicodeError:
        raise SystemExit("mnemonic-proxy: %s: invalid UTF-8" % label) from None
    except OSError as e:
        raise SystemExit("mnemonic-proxy: cannot read %s: %s" % (label, e)) from None
    if not key:
        raise SystemExit("mnemonic-proxy: %s is empty" % label)
    return key


def serve(a, raw_cfg, cfg, origin=None):
    """Run only while main owns the data directory's maintenance lock."""
    # The archive is plaintext, so an open proxy on a reachable address is an open archive. The key clients are
    # checked against comes from a file (--client-key-file): a separate one also keeps the engine's key from being
    # handed to whoever is allowed to use the proxy.
    if not hasattr(a, "client_key"):
        resolve_keys(a)   # direct callers; main has already read each file once
    client_key = a.client_key
    if not client_key and not is_loopback(a.host):
        print("[mnemonic-proxy] warning: bound to %s with no client key: anyone who can reach this port reads and "
              "writes the archive and the engine. Add --client-key-file or bind to 127.0.0.1." % a.host,
              file=sys.stderr, flush=True)
    if (cfg.slot_save or cfg.live_dump) and not cfg.data_dir:
        cfg.data_dir = os.path.abspath(a.data)
    counter = TokenCounter(cfg.chars_per_token, a.tokenizer, template_tools_format=cfg.template_tools_format)
    if a.tokenizer is not None and not counter.exact:
        raise ValueError("cannot load the explicitly requested --tokenizer: %s. "
                         "Install 'mnemonic-proxy[exact]' in this interpreter and check the tokenizer path/format; "
                         "omit --tokenizer only if estimated counting is intended. Refusing to start with an "
                         "estimated window guard." % counter.kind)
    profile_specs, default_profile = [], ""
    if "profiles" in raw_cfg:
        from .profiles import load_profiles
        # Validate every profile tokenizer/template before touching the engine or opening a listener.
        profile_specs, default_profile = load_profiles(raw_cfg, cfg, a.tokenizer)
    up = Upstream(a.upstream, a.api_key)
    journal = Journal(os.path.join(a.data, "journal.jsonl"), stderr=True)
    counter.journal = journal        # rejected calibration samples must be visible in the journal
    from .engines import SAVE_PRODUCING, ensure_slot_dir, mkdir_hint
    from .engines import setup as setup_engine, window_mismatch, window_problems
    # Keep the 0.3.34 setup; individual profile windows are checked on selection.
    decisions: list = []
    engine = setup_engine(cfg, up, journal, explicit=set(raw_cfg), counter=counter, decisions=decisions,
                          log=lambda m: print(m, file=sys.stderr, flush=True), data_dir=a.data,
                          origin=origin, mark=True)
    if (cfg.slot_save or cfg.live_dump) and not cfg.data_dir:
        cfg.data_dir = os.path.abspath(a.data)
    # 0.3.22: only create a local session directory for the legacy runtime here.
    if not profile_specs and any(getattr(cfg, k, False) for k in SAVE_PRODUCING):
        outcome, detail = ensure_slot_dir(cfg.slot_dir, a.upstream)
        if outcome == "created":
            print("[mnemonic-proxy] created the session folder %s (slot_dir); it must be the engine's "
                  "--slot-save-path" % cfg.slot_dir, file=sys.stderr, flush=True)
            journal.log("slot_dir_created", slot_dir=cfg.slot_dir)
        elif outcome in ("failed", "remote"):
            why = ("could not create it: " + detail if outcome == "failed"
                   else "the engine is not on this host, so it was not created")
            print("[mnemonic-proxy] warning: slot_dir %s does not exist, %s. %s. Saved state will fail until "
                  "then; everything else works." % (cfg.slot_dir, why, mkdir_hint(cfg.slot_dir)),
                  file=sys.stderr, flush=True)
            journal.log("slot_dir_missing", slot_dir=cfg.slot_dir, outcome=outcome, error=detail)
    small = [] if profile_specs else window_problems(cfg, engine, set(raw_cfg))
    if engine.router_state is not None:
        # 0.3.7: which model saved which slot file must survive a proxy restart (data folder, always)
        from .router import OWNERS_FILE, SlotOwners
        engine.router_state.owners = SlotOwners(os.path.join(os.path.abspath(a.data), OWNERS_FILE))
    big = [] if profile_specs else window_mismatch(cfg, engine, set(raw_cfg))
    if small:
        journal.log("refused_small_window", problems=[e for e, _ in small + big])
        raise SystemExit("mnemonic-proxy: refusing to start, the context window is too small.\n" + "\n".join(
            "  %s\n  -> %s" % p for p in small + big))
    if big:
        journal.log("refused_window_over_engine", problems=[e for e, _ in big])
        raise SystemExit("mnemonic-proxy: refusing to start, the config window is bigger than the engine context.\n"
                         + "\n".join("  %s\n  -> %s" % p for p in big))
    proxy = Proxy(cfg, up, Store(os.path.join(a.data, "archive.sqlite")), journal, counter, mode=a.mode)
    proxy.engine = engine
    if profile_specs:
        from .profiles import ProfileProxy
        proxy = ProfileProxy(proxy, a, raw_cfg, profile_specs, default_profile)
    elif cfg.autosave:
        proxy.enable_autosave()
    if cfg.kv_archive and not profile_specs:
        from .kvarchive import enable as enable_kv_archive, zstd
        if zstd is None:
            raise SystemExit("mnemonic-proxy: kv_archive requires Python >= 3.14 (compression.zstd); "
                             "running on Python %d.%d. Set \"kv_archive\": false or upgrade Python."
                             % sys.version_info[:2])
        enable_kv_archive(proxy)
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(proxy, client_key))
    # Request threads stay daemonic: with HTTP/1.1 keep-alive an idle client connection would otherwise block
    # shutdown forever. The data lock is released by the OS when the process exits.
    srv.daemon_threads = True
    saved_on = bool(engine.slot_save and any(getattr(cfg, k, False) for k in SAVE_PRODUCING))
    print("[mnemonic-proxy] %s:%d -> %s (engine %s, saved state %s) mode=%s window=%s tokens=%s anchor=%s auth=%s" % (
        a.host, a.port, a.upstream, engine.kind + (" router" if engine.router else ""),
        "yes" if saved_on else "off (optional)" if engine.slot_save else "no", a.mode,
        "per model (n_ctx)" if engine.router else ("%s (read from %s before each request)" % (
            cfg.window, engine.flavor) if engine.flavor else cfg.window), proxy.tc.kind, cfg.mask_anchor,
        "api key required" if client_key else "open"),
          file=sys.stderr, flush=True)
    for summary in profile_specs:
        s = summary.summary()
        print("[mnemonic-proxy] profile %s: tokenizer=%s template=%s slot_dir=%s window=%s (%s)" % (
            s["profile"], s["tokenizer"], s["template"], s["slot_dir"] or "-", s["window"], s["window_source"]),
              file=sys.stderr, flush=True)
    if not saved_on:
        from .engines import BASE_MODE, saved_state_later
        print("[mnemonic-proxy] saved state off: the proxy works without it (%s). %s"
              % (BASE_MODE, saved_state_later(engine.kind)), file=sys.stderr, flush=True)
    # 0.3.23: no silent choice. What the automatic configuration picked for this engine and this machine,
    # with the reason and the way to force it otherwise (`check --explain-config` prints the full picture).
    # 0.3.24: one line first on which of the three cases this data folder is, so a restart that changes the
    # applied values can never be a surprise.
    if cfg.auto_config:
        from .autoconfig import origin_line as _origin_line
        print("[mnemonic-proxy] auto config: %s"
              % _origin_line(origin[0] if origin else engine.data_origin, engine.data_origin_why),
              file=sys.stderr, flush=True)
    for d in decisions:
        if d.changed:
            from .autoconfig import fmt as _fmt_value
            print("[mnemonic-proxy] auto config: %s = %s, %s%s"
                  % (d.field, _fmt_value(d.value), d.why,
                     " (to force it otherwise: %s)" % d.override if d.override else ""),
                  file=sys.stderr, flush=True)
    from . import __version__
    journal.log("startup", version=__version__, window=cfg.window, margin=cfg.window_margin,
                guard=cfg.window_guard, template="pack" if counter.prompt_template else "builtin-qwen",
                image_tokens=cfg.image_tokens)
    if cfg.image_tokens <= 0:
        # A picture cannot be priced at zero: the guard will refuse those requests. Said at startup, so it is not
        # discovered in the middle of a turn (the bound is the operator's, the engine does not publish its clamp).
        print("[mnemonic-proxy] image_tokens=%d: requests carrying a picture will be refused; set image_tokens to "
              "an upper bound >= the engine's vision.max_tokens + 2" % cfg.image_tokens, file=sys.stderr, flush=True)
    print("[mnemonic-proxy] events: stderr + %s; recent events: /v1/strata/journal" % journal.path,
          file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        quiescent = proxy.close()
        srv.server_close()
        if not quiescent:
            # Fast-stop contract: SQLite and the data lock must outlive every
            # daemon still using them. Avoid interpreter teardown and release
            # everything together at process death, not while workers can run.
            os._exit(0)


if __name__ == "__main__":
    main()
