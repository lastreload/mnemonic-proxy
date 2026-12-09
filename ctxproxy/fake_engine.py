# Author: Maurizio Verde — LastReload
"""Motore finto HTTP (solo stdlib) per i test, la demo e `check` in CI: OpenAI /v1/chat/completions + /slots/0.

- Registra ogni richiesta ricevuta (self.requests) e il prompt "fisico" renderizzato in modo deterministico.
- Simula la cache a prefisso: cached_tokens = prefisso comune (in caratteri / 3.5) col prompt precedente;
  timings.prompt_n = token letti davvero. Così il giornale del proxy riceve reused/prompt_read come da Strata.
- `policy(body) -> message` decide la risposta (default: testo fisso). Le richieste di note e di sigillo sono
  riconosciute dal loro marcatore.
"""
from __future__ import annotations

import json
import math
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def render(body: dict) -> str:
    """Rendering deterministico del prompt (stand-in del template chat): ciò che conta è che due liste di messaggi
    uguali diano la stessa stringa e che un messaggio cambiato cambi la stringa da quel punto in poi.

    `chat_template_kwargs["tools"]` ha la PRECEDENZA sull'array `tools`, come il motore reale: il template riceve
    extra_context e il parametro `tools` serve solo a grammatica e parser (llama.cpp common/chat.cpp:894-902,
    misurato in workspaces/mp-issue90-cache-native). Senza questa precedenza il motore finto non potrebbe mostrare
    la differenza fra il catalogo RESO e l'array di GRAMMATICA."""
    ctk = body.get("chat_template_kwargs")
    tools = ctk["tools"] if isinstance(ctk, dict) and "tools" in ctk else body.get("tools")
    out = ["<tools>" + json.dumps(tools or [], sort_keys=True, ensure_ascii=False) + "</tools>"]
    for m in body.get("messages") or []:
        out.append("<|im_start|>%s\n%s%s%s<|im_end|>\n" % (
            m.get("role"), json.dumps(m.get("content"), ensure_ascii=False),
            json.dumps(m.get("tool_calls"), sort_keys=True, ensure_ascii=False) if m.get("tool_calls") else "",
            m.get("tool_call_id") or ""))
    return "".join(out)


def probs_entries(spec, post_sampling: bool = False) -> list:
    """Scripted token probabilities -> the entries a real engine puts in its reply.

    `spec` is what a test's policy wrote in `_probs`: either `(token, p_top1, p_top2)` tuples or ready dicts
    `{"token":…, "p1":…, "p2":…}`. `p_top1` is the probability of the MOST LIKELY token at that position (the
    scripted token is taken to be that one, as a greedy engine would) and `p_top2` that of the runner-up.

    A dict carrying `"raw"` is passed through **verbatim**, exactly as written: that is how a test puts a
    real wire record on the wire (an escaped split-byte token, an explicitly zero runner-up, a malformed
    number, a sampled token that is not top-1) instead of a record this helper normalized into a valid one.

    Shapes produced (both documented by the engines, see ctxproxy/uncertain.py):
      post_sampling=False  {"token", "logprob", "bytes", "top_logprobs": [{"token", "logprob", "bytes"}]}
      post_sampling=True   {"token", "prob",    "bytes", "top_probs":    [{"token", "prob",    "bytes"}]}
    """
    def one(p):
        return math.log(p) if p > 0 else -9999.0

    out = []
    for item in spec or ():
        if isinstance(item, dict) and "raw" in item:
            out.append(item["raw"])
            continue
        if isinstance(item, dict):
            tok, p1, p2 = item.get("token", ""), float(item.get("p1", 1.0)), float(item.get("p2", 0.0))
        else:
            tok, p1, p2 = item[0], float(item[1]), float(item[2]) if len(item) > 2 else 0.0
        alt = "\u00ab?\u00bb"            # a runner-up that is never the scripted token
        tops = [(tok, p1)] + ([(alt, p2)] if p2 > 0 else [])
        if post_sampling:
            out.append({"id": len(out), "token": tok, "prob": p1, "bytes": list(tok.encode("utf-8")),
                        "top_probs": [{"id": i, "token": t, "prob": p, "bytes": list(t.encode("utf-8"))}
                                      for i, (t, p) in enumerate(tops)]})
        else:
            out.append({"id": len(out), "token": tok, "logprob": one(p1), "bytes": list(tok.encode("utf-8")),
                        "top_logprobs": [{"id": i, "token": t, "logprob": one(p), "bytes": list(t.encode("utf-8"))}
                                         for i, (t, p) in enumerate(tops)]})
    return out


class FakeEngine:
    def __init__(self, policy=None, cpt: float = 3.5, flavor: str = "strata", slot_save: bool = True,
                 n_slots: int = 1, n_ctx: int = 131072, reject_empty_save: bool = False,
                 models: dict[str, int] | None = None):
        """flavor: strata (/v1/status) | llama (llama-server: /props, /slots, /tokenize, 400 per file mancante,
        id_task che cresce di più di 1 per richiesta, 501 sulle azioni slot senza --slot-save-path) | ds4
        (ds4-server: /v1/models con owned_by "ds4.c", niente slot, id `call_<hex>` generati dal motore, 400 su un
        risultato di strumento con id sconosciuto, conteggio delle chiamate rimandate con id noto/sconosciuto) | openai
        (solo /v1/chat/completions) | ollama / lmstudio (0.3.8: contesto esposto, taglio silenzioso, vedi sotto) |
        strata-poly (Strata status/API, documented #28 fatal reply to SAVE/RESTORE)."""
        self.flavor, self.slot_save, self.n_slots, self.n_ctx = flavor, slot_save, n_slots, n_ctx
        # Optional one-active-model mode for profile tests: model id -> n_ctx. A switch invalidates the live slot,
        # while saved files deliberately remain restorable by the fake engine (the proxy must enforce ownership).
        self.models = dict(models or {})
        self.active_model = next(iter(self.models), None)
        if self.active_model is not None:
            self.n_ctx = self.models[self.active_model]
        self.saved_by: dict[str, str] = {}
        self.restores: list[tuple] = []
        self.model_switches = 0
        self.session_unsupported_models = None  # None: every poly model; a set limits refusal to those exact ids
        self.slot_errors = []                  # optional (HTTP status, message) replies, consumed once per slot call
        # Strata 0.2.x: /slots reports the empty slot, whose state cannot be saved.
        self.reject_empty_save = reject_empty_save
        self.id_task = 0
        self.policy = policy or (lambda body: {"role": "assistant", "content": "ok"})
        self.requests: list[dict] = []
        self.prompts: list[str] = []
        self.slots: list[tuple] = []
        self.files: dict[str, str] = {}
        self.cancelled = 0
        self.resets = 0                  # streams the fake broke with a connection reset (`_reset_after`)
        self.probs_requests: list = []   # every chat request that carried logprobs/top_logprobs, as sent
        self.cpt = cpt
        self.live = ""
        self.srv = None
        self.started = 1000
        self.n_requests = 0
        self.busy = False
        self.ds4_memory: dict = {}      # flavor ds4: id -> argomenti campionati (exact DSML tool replay)
        self.ds4_live_ids: set = set()
        self.ds4_replay = {"mem": 0, "canonical": 0, "missing_ids": []}
        self.rejected: list = []
        # 0.3.3 strict window (worst-case engine for the window guard): `strict_window` = True rejects with HTTP 400
        # every chat request with prompt + max_tokens > n_ctx (and one without max_tokens: the engine would run to
        # the window). `counter(body)` -> prompt tokens (default: the proxy's exact count is passed in by tests).
        self.strict_window = False
        self.counter = None
        self.violations: list = []
        self.checked = 0
        # 0.3.8 flavors "ollama" / "lmstudio": generic engines that expose their runtime context (GET /api/ps,
        # GET /api/v0/models) and, like the real ones, CUT an over-long prompt in silence and answer 200
        # (Ollama: oldest messages dropped; LM Studio: the middle dropped). `loaded` False = no model in memory yet:
        # the first chat request loads it (with `load_ctx`, default n_ctx).
        self.model = "qwen3:4b-instruct-2507-q4_K_M" if flavor == "ollama" else "qwen3-4b"
        self.loaded = True
        self.load_ctx = None
        self.loads = 0
        self.truncated: list = []
        self.read_override = None
        # 0.3.23: what the automatic configuration reads. `version`: Strata /v1/status "engine", llama /props
        # "build_info"; `gpu`: the GPU figures Strata reports in /v1/status (None = the engine says nothing).
        self.version = "0.1.51" if flavor in ("strata", "strata-poly") else "6123 (fake)"
        # issue #90: il template che il motore dichiara in /props (vuoto = la chiave non compare, come i motori
        # che non la espongono). Serve al gate della separazione catalogo-reso / array-di-grammatica.
        self.chat_template = ""
        self.gpu = flavor in ("strata", "strata-poly")
        # Token probabilities (uncertainty alarm, uncertain.py). The policy scripts them per token with the
        # private key `_probs` in its message; they appear in the reply ONLY when the request asked for them
        # (`logprobs`), which is what makes capability detection and the byte-for-byte identity testable.
        #   probs_shape      "oai" = choices[0].logprobs.content (OpenAI and llama.cpp /v1/chat/completions)
        #                    "llama_native" = completion_probabilities (llama.cpp /completion)
        #   ignore_logprobs  the engine accepts the request and answers WITHOUT probabilities
        #   reject_logprobs  the engine refuses the request with HTTP 400 (unknown field)
        #   reject_logprobs_stream_tools  what a real llama.cpp does: `logprobs` is refused when `stream`
        #                    is true AND the tools array is not empty (server-common.cpp), and accepted on
        #                    the same engine for a non-streaming request. On by default for the llama
        #                    flavor, because that is the engine's documented validation.
        self.probs_shape = "oai"
        self.ignore_logprobs = False
        self.reject_logprobs = False
        self.reject_logprobs_stream_tools = flavor == "llama"
        self.probs_asked = 0
        self.probs_asked_stream = 0

    def activate_model(self, name) -> bool:
        """Select the one active model. False = this multi-model fake does not serve the requested id."""
        if not self.models:
            return True
        name = str(name or "")
        if name not in self.models:
            return False
        if name != self.active_model:
            self.active_model = name
            self.n_ctx = self.models[name]
            self.live = ""                 # one active model: its predecessor no longer occupies the slot
            self.started += 1
            self.model_switches += 1
        return True

    # ---- Ollama / LM Studio (flavor "ollama" | "lmstudio") ----
    def generic_get(self, path: str):
        if self.flavor == "ollama":
            if path.startswith("/api/version"):
                return 200, {"version": "0.40.6"}
            if path.startswith("/api/ps"):
                return 200, {"models": [{"name": self.model, "model": self.model, "size": 1, "digest": "x",
                                         "details": {"family": "qwen3"}, "expires_at": "2026-10-19T13:00:00Z",
                                         "size_vram": 1, "context_length": self.n_ctx}] if self.loaded else []}
            if path.startswith("/v1/models"):
                return 200, {"object": "list", "data": [{"id": self.model, "object": "model", "owned_by": "library"}]}
            if path == "/":
                return 200, "Ollama is running"
            return 404, {"error": "404 page not found"}
        if path.startswith("/api/v0/models"):
            m = {"id": self.model, "object": "model", "type": "llm", "publisher": "qwen", "arch": "qwen3",
                 "state": "loaded" if self.loaded else "not-loaded", "max_context_length": 262144}
            if self.loaded:
                m["loaded_context_length"] = self.n_ctx
            return 200, {"object": "list", "data": [m]}
        if path.startswith("/v1/models"):
            return 200, {"object": "list", "data": [{"id": self.model, "object": "model", "owned_by": "organization_owner"}]}
        return 200, {"error": "Unexpected endpoint or method. (GET %s)" % path}     # LM Studio answers 200

    def generic_cut(self, body: dict) -> dict:
        """Silent truncation of the real engines: the body the engine really reads (prompt_tokens follows it)."""
        if not self.loaded:
            self.loaded = True
            self.loads += 1
            if self.load_ctx:
                self.n_ctx = self.load_ctx
        count = (lambda b: int(self.counter(b))) if self.counter else (lambda b: int(len(render(b)) / self.cpt))
        p = count(body)
        if p <= self.n_ctx:
            return body
        msgs = list(body.get("messages") or [])
        if self.flavor in ("ollama", "openai_cut"):   # drop the oldest messages after the system prompt
            head, target = (1 if msgs and msgs[0].get("role") == "system" else 0), self.n_ctx
            while len(msgs) > head + 1 and count({**body, "messages": msgs}) > target:
                del msgs[head]
        else:                                 # LM Studio: keep beginning and end, drop the middle (measured 0.3-0.45)
            target = int(self.n_ctx * 0.4)
            while len(msgs) > 2 and count({**body, "messages": msgs}) > target:
                del msgs[len(msgs) // 2]
        out = {**body, "messages": msgs}
        read = min(count(out), target)        # a single long message is cut inside
        self.truncated.append({"prompt": p, "read": read, "n_ctx": self.n_ctx})
        self.read_override = read
        return out

    def window_check(self, body: dict) -> str | None:
        self.checked += 1
        p = int(self.counter(body)) if self.counter else int(len(render(body)) / self.cpt)
        mt = body.get("max_completion_tokens") or body.get("max_tokens")
        if not isinstance(mt, int) or mt <= 0 or p + mt > self.n_ctx:
            v = {"prompt": p, "max_tokens": mt, "n_ctx": self.n_ctx,
                 "reasoning_budget_tokens": body.get("reasoning_budget_tokens")}
            self.violations.append(v)
            return "request (%d tokens) exceeds the available context size (%d tokens)" % (p + (mt or 0), self.n_ctx)
        rb = body.get("reasoning_budget_tokens")
        if isinstance(rb, int) and rb > 0 and rb >= mt:
            self.violations.append({"prompt": p, "max_tokens": mt, "reasoning_budget_tokens": rb, "inv": 2})
            return "reasoning_budget_tokens %d >= max_tokens %d" % (rb, mt)
        return None

    def restart(self):
        """Come un riavvio di Strata: la conversazione in memoria si perde, i file di sessione restano."""
        self.live = ""
        self.started += 1
        self.n_requests = 0
        self.id_task = 0

    def slots_list(self) -> list:
        return [{"id": i, "n_ctx": self.n_ctx // self.n_slots, "is_processing": bool(self.busy) and i == 0,
                 "id_task": self.id_task if i == 0 else -1, "n_prompt_tokens": int(len(self.live) / self.cpt)}
                for i in range(self.n_slots)]

    def status(self) -> dict:
        # Keep both active-model selection and the current engine capability evidence.
        return {"service": "strata", "loaded": True, "started": self.started, "engine": self.version,
                **({"model": self.active_model} if self.active_model is not None else {}),
                "context": {"native": self.n_ctx, "max_positions": self.n_ctx},
                "concurrency": {"serving": self.n_slots, "requested": self.n_slots},
                "machine": {"gpu": {"name": "fake", "total_mib": 12288, "used_mib": 8192}} if self.gpu else {},
                "activity": {"requests": self.n_requests, "in_flight": int(self.busy)}}

    # ---- ds4-server (flavor="ds4"): comportamento verificato su ds4_server.c ----
    def ds4_check(self, body: dict) -> str | None:
        """Come anthropic_validate_tool_results / responses_validate_tool_outputs: un risultato di strumento con un
        id che non è né nella storia rimandata (chiamata assistant precedente) né nello stato vivo -> errore
        «replay full history». (Il vero ds4 lo fa su /v1/messages e /v1/responses; qui anche su chat, più severo.)"""
        seen = set()
        for m in body.get("messages") or []:
            if m.get("role") == "assistant":
                seen.update(c.get("id") for c in m.get("tool_calls") or [])
            elif m.get("role") == "tool":
                cid = m.get("tool_call_id")
                if cid not in seen and cid not in self.ds4_live_ids:
                    return ("continuation state is not available for tool_call_id %s; retry by replaying the full "
                            "messages history" % cid)
        return None

    def ds4_after(self, body: dict, msg: dict) -> dict:
        """Ripresa per id: per ogni tool call rimandata, id noto = testo campionato esatto (mem), id sconosciuto =
        rendering canonico (il prefisso può cambiare). Poi id nuovi `call_<hex>` alle chiamate del modello."""
        for m in body.get("messages") or []:
            for c in (m.get("tool_calls") or []) if m.get("role") == "assistant" else []:
                if c.get("id") in self.ds4_memory:
                    self.ds4_replay["mem"] += 1
                else:
                    self.ds4_replay["canonical"] += 1
                    self.ds4_replay["missing_ids"].append(c.get("id"))
        calls = []
        for c in msg.get("tool_calls") or []:
            c = dict(c)
            if not c.get("id"):
                c["id"] = "call_" + uuid.uuid4().hex
            self.ds4_memory[c["id"]] = (c.get("function") or {}).get("arguments")
            calls.append(c)
        self.ds4_live_ids = {c["id"] for c in calls}
        return {**msg, "tool_calls": calls} if calls else msg

    def handle_chat(self, body: dict) -> dict:
        if not self.models:                       # profile mode switches the model elsewhere (#45)
            self.active_model = str(body.get("model") or "") or None
        p = render(body)
        common = 0
        for a, b in zip(self.live, p):
            if a != b:
                break
            common += 1
        self.requests.append(body)
        self.prompts.append(p)
        self.n_requests += 1
        self.id_task += 3
        msg = self.policy(body)
        probs = msg.pop("_probs", None) if isinstance(msg, dict) else None
        # TEST INSTRUMENT (declared, third review): a policy may return `_alt` = [message, ...] to make the
        # engine answer with MORE THAN ONE choice, which is what an `n > 1` request asks of a real engine.
        # Nothing in the product reads this key; it exists so the n>1 bypass can be exercised end to end.
        alt = msg.pop("_alt", None) if isinstance(msg, dict) else None
        if self.flavor == "ds4":
            msg = self.ds4_after(body, msg)
        self.live = p
        pt = int(len(p) / self.cpt)
        if self.counter is not None:               # strict window: report the same exact count it enforces
            pt = int(self.counter(body))
        if self.read_override is not None:         # ollama / lmstudio: prompt cut inside a message
            pt, self.read_override = self.read_override, None
        cached = int(common / self.cpt)
        finish = "tool_calls" if msg.get("tool_calls") else "stop"
        ct = int(len(json.dumps(msg)) / self.cpt)
        r = {"id": "chatcmpl-" + uuid.uuid4().hex[:8], "object": "chat.completion", "created": int(time.time()),
             "model": self.active_model or "fake", "choices": [{"index": 0, "message": msg,
                                                                "finish_reason": finish}],
             "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct,
                       "prompt_tokens_details": {"cached_tokens": cached}},
             "timings": {"cache_n": cached, "prompt_n": pt - cached, "prompt_ms": (pt - cached) * 0.4}}
        if probs and body.get("logprobs") and not self.ignore_logprobs:
            self.probs_asked += 1
            entries = probs_entries(probs, post_sampling=self.probs_shape == "post_sampling")
            if self.probs_shape == "oai":
                r["choices"][0]["logprobs"] = {"content": entries, "refusal": None}
            else:                                  # llama.cpp /completion shape, both naming variants
                r["completion_probabilities"] = entries
        for k, extra in enumerate(alt or ()):      # declared test instrument, see `_alt` above
            r["choices"].append({"index": k + 1, "message": extra,
                                 "finish_reason": "tool_calls" if extra.get("tool_calls") else "stop"})
        return r

    def start(self, port: int = 0):
        eng = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, st, obj):
                d = json.dumps(obj).encode()
                self.send_response(st)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(d)))
                self.end_headers()
                self.wfile.write(d)

            def do_GET(self):
                if eng.models and self.path.startswith("/v1/models"):
                    return self._send(200, {"object": "list", "data": [
                        {"id": mid, "object": "model", "owned_by": "fake", "context_length": n}
                        for mid, n in eng.models.items()]})
                if eng.flavor == "openai_cut":
                    return self._send(404, {"error": {"message": "not found"}})
                if eng.flavor in ("ollama", "lmstudio"):
                    st, obj = eng.generic_get(self.path)
                    return self._send(st, obj)
                if eng.flavor == "llama":
                    if self.path.startswith("/props"):
                        return self._send(200, {"default_generation_settings": {"n_ctx": eng.n_ctx // eng.n_slots},
                                                "total_slots": eng.n_slots,
                                                "model_path": "/m/%s.gguf" % (eng.active_model or "fake-0.6B"),
                                                "build_info": eng.version,
                                                **({"chat_template": eng.chat_template} if eng.chat_template
                                                   else {})})
                    if self.path.startswith("/slots"):
                        return self._send(200, eng.slots_list())
                    if self.path.startswith("/health"):
                        return self._send(200, {"status": "ok"})
                    if self.path.startswith("/v1/models"):
                        return self._send(200, {"object": "list", "data": [{"id": "fake-0.6B.gguf"}]})
                    return self._send(404, {"error": {"code": 404, "message": "File Not Found"}})
                if eng.flavor == "openai":
                    if self.path.startswith("/v1/models"):
                        return self._send(200, {"data": [{"id": "fake"}]})
                    return self._send(404, {"error": {"message": "not found"}})
                if eng.flavor == "ds4":
                    if self.path == "/v1/models":
                        mk = lambda i: {"id": i, "object": "model", "created": 1767225600, "owned_by": "ds4.c",  # noqa
                                        "name": "Qwen3.8-Flash-Next", "context_length": eng.n_ctx,
                                        "top_provider": {"context_length": eng.n_ctx}}
                        return self._send(200, {"object": "list", "data": [
                            mk("qwen3.8-flash-next"), mk("qwen3.8-flash-next-chat"),
                            mk("qwen3.8-flash-next-reasoner")]})
                    return self._send(404, {"error": {"message": "unknown endpoint"}})
                if eng.flavor == "strata" and eng.reject_empty_save and self.path == "/slots":
                    return self._send(200, [{k: s[k] for k in ("id", "n_ctx", "is_processing", "n_prompt_tokens")}
                                            for s in eng.slots_list()])
                if self.path.startswith("/v1/status"):
                    return self._send(200, eng.status())
                self._send(200, {"status": "ok", "fake": True})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if eng.models and (self.path.startswith("/v1/chat") or self.path.startswith("/slots/")):
                    if not eng.activate_model(body.get("model")):
                        return self._send(400, {"error": {"message": "unknown model %r; models: %s" % (
                            body.get("model"), ", ".join(eng.models)), "type": "invalid_request_error"}})
                if eng.flavor == "openai" and not self.path.startswith("/v1/chat"):
                    return self._send(404, {"error": {"message": "not found"}})
                if eng.flavor in ("ollama", "lmstudio", "openai_cut"):
                    if not self.path.startswith("/v1/chat"):
                        return self._send(404, {"error": {"message": "not found"}})
                    name = str(body.get("model") or "")
                    if eng.flavor == "ollama" and name not in (eng.model, eng.model + ":latest"):
                        return self._send(404, {"error": {"message": "model \"%s\" not found, try pulling it first"
                                                          % name, "type": "api_error"}})
                    body = eng.generic_cut(body)
                if eng.flavor == "ds4":
                    if not self.path.startswith("/v1/chat/completions"):
                        eng.slots.append(("unexpected", self.path, len(eng.live)))
                        return self._send(404, {"error": {"message": "unknown endpoint"}})
                    err = eng.ds4_check(body)
                    if err:
                        eng.rejected.append(err)
                        return self._send(400, {"error": {"message": err, "type": "invalid_request_error"}})
                if eng.flavor == "llama" and self.path.startswith("/tokenize"):
                    return self._send(200, {"tokens": list(range(int(len(body.get("content") or "") / eng.cpt)))})
                if eng.flavor == "llama" and self.path.startswith("/slots/"):
                    sid = int(self.path.split("/")[2].split("?")[0])
                    action = self.path.split("action=")[-1]
                    if not eng.slot_save:
                        return self._send(501, {"error": {"code": 501, "message": "This server does not support "
                                                          "slots action. Start it with `--slot-save-path`"}})
                    if action not in ("save", "restore", "erase"):
                        return self._send(400, {"error": {"code": 400, "message": "Invalid action"}})
                    if sid != 0:
                        return self._send(400, {"error": {"code": 400, "message": "Invalid slot ID"}})
                    fn = body.get("filename")
                    eng.slots.append((action, fn, len(eng.live)))
                    if action == "save":
                        eng.files[fn] = eng.live
                        if eng.active_model is not None:
                            eng.saved_by[fn] = eng.active_model
                        return self._send(200, {"id_slot": sid, "filename": fn, "n_saved": int(len(eng.live) / eng.cpt),
                                                "n_written": len(eng.live) * 10, "timings": {"save_ms": 1.0}})
                    if action == "restore":
                        if fn not in eng.files:
                            return self._send(400, {"error": {"code": 400, "message": "Unable to restore slot: No "
                                                              "available space in KV cache or invalid slot save file"}})
                        eng.restores.append((eng.active_model, fn, eng.saved_by.get(fn)))
                        eng.live = eng.files[fn]
                        return self._send(200, {"id_slot": sid, "filename": fn,
                                                "n_restored": int(len(eng.live) / eng.cpt),
                                                "n_read": len(eng.live) * 10, "timings": {"restore_ms": 1.0}})
                    eng.live = ""
                    return self._send(200, {"id_slot": sid, "n_erased": 1})
                if self.path.startswith("/slots/0"):
                    action = self.path.split("action=")[-1]
                    eng.slots.append((action, body.get("filename"), len(eng.live)))
                    if not eng.slot_save:
                        return self._send(501, {"error": {"code": 501, "message":
                            "slot save/restore is disabled (start the server with --slot-save-path DIR)",
                            "type": "invalid_request_error"}})
                    if eng.slot_errors:
                        status, message = eng.slot_errors.pop(0)
                        return self._send(status, {"error": {"code": status, "message": message,
                            "type": "server_error" if status >= 500 else "invalid_request_error"}})
                    unsupported = eng.flavor == "strata-poly" and (
                        eng.session_unsupported_models is None or eng.active_model in eng.session_unsupported_models)
                    if action == "save":
                        if unsupported:
                            message = ("the engine answered a session save with 'ERR expected: GEN <max_new> "
                                       "<id,id,...> or GENI <max_new> image_pad=<id> <file> <id,id,...>'; "
                                       "the server ended the engine; the next request starts the engine again")
                            return self._send(500, {"error": {"code": 500, "message": message,
                                                              "type": "server_error"}})
                        if eng.reject_empty_save and not eng.live:
                            return self._send(400, {"error": {"code": 400, "message": "no complete session to save",
                                                              "type": "invalid_request_error", "kind": "invalid"}})
                        eng.files[body.get("filename")] = eng.live
                        if eng.active_model is not None:
                            eng.saved_by[body.get("filename")] = eng.active_model
                    elif action == "restore":
                        if body.get("filename") not in eng.files:
                            return self._send(404, {"error": {"message": "file non trovato"}})
                        if unsupported:
                            message = ("the engine answered a session restore with 'ERR expected: GEN <max_new> "
                                       "<id,id,...> or GENI <max_new> image_pad=<id> <file> <id,id,...>'; "
                                       "the server ended the engine; the next request starts the engine again")
                            return self._send(500, {"error": {"code": 500, "message": message,
                                                              "type": "server_error"}})
                        eng.restores.append((eng.active_model, body.get("filename"),
                                             eng.saved_by.get(body.get("filename"))))
                        eng.live = eng.files[body.get("filename")]
                    return self._send(200, {"id_slot": 0, "filename": body.get("filename"),
                                            "n_saved": int(len(eng.live) / eng.cpt),
                                            "n_restored": int(len(eng.live) / eng.cpt),
                                            "n_written": len(eng.live) * 10, "timings": {"save_ms": 1.0}})
                if self.path.startswith("/v1/chat") and (body.get("logprobs") is not None
                                                         or "top_logprobs" in body):
                    # Recorded BEFORE any validation: a count of ACCEPTED requests cannot prove that no
                    # forbidden request was sent (third review, test strength). Both fields count, because
                    # llama.cpp rejects a standalone `top_logprobs` too.
                    if body.get("stream"):
                        eng.probs_asked_stream += 1
                    eng.probs_requests.append({k: body.get(k) for k in
                                               ("logprobs", "top_logprobs", "stream")} |
                                              {"tools": len(body.get("tools") or [])})
                if eng.reject_logprobs and self.path.startswith("/v1/chat") and body.get("logprobs") is not None:
                    # an engine that does not know the field: the proxy must fall back, not lose the turn
                    return self._send(400, {"error": {"message": "unknown field 'logprobs'",
                                                      "type": "invalid_request_error"}})
                if eng.reject_logprobs_stream_tools and self.path.startswith("/v1/chat"):
                    # llama.cpp's own request validation, mirrored (tools/server/server-common.cpp):
                    #   * `logprobs` TRUE with stream and a non-empty tools array -> refused;
                    #   * `logprobs: false` with the same shape -> accepted (nothing is asked for);
                    #   * `top_logprobs` NON-NULL without a true `logprobs` -> refused, whatever the shape;
                    #     an explicit `top_logprobs: null` is accepted, like the upstream predicate, which
                    #     tests the value and not the key (fourth review, R6).
                    # The previous predicate ("logprobs is not null") got both of the edge cases wrong and
                    # hid wire-level regressions (third review, test strength).
                    if body.get("top_logprobs") is not None and not body.get("logprobs"):
                        return self._send(400, {"error": {
                            "message": "top_logprobs requires logprobs", "type": "invalid_request_error"}})
                    if body.get("logprobs") and body.get("stream") and (body.get("tools") or []):
                        return self._send(400, {"error": {
                            "message": "logprobs is not supported with stream and tools",
                            "type": "invalid_request_error"}})
                if eng.strict_window and self.path.startswith("/v1/chat"):
                    err = eng.window_check(body)
                    if err:
                        return self._send(400, {"error": {"message": err, "type": "exceed_context_size_error"}})
                if body.get("stream"):
                    return self.do_POST_stream(body)
                self._send(200, eng.handle_chat(body))

            def do_POST_stream(self, body):
                r = eng.handle_chat(body)
                msg = dict(r["choices"][0]["message"])
                slow = msg.pop("_slow", 0)
                cut = msg.pop("_cut", False)     # lo stream finisce senza il pezzo finale (connessione rotta)
                reset_after = msg.pop("_reset_after", None)   # chunk index after which the socket is RESET
                reset = reset_after is not None
                deltas = msg.pop("_deltas", None)
                base = {k: r[k] for k in ("id", "object", "created", "model")}
                base["object"] = "chat.completion.chunk"
                entries = ((r["choices"][0].get("logprobs") or {}).get("content")
                           or r.get("completion_probabilities") or [])
                native = "completion_probabilities" in r

                def ch(delta, fin=None, choice=None, **x):
                    c = {"index": 0, "delta": delta, "finish_reason": fin}
                    if choice:
                        c.update(choice)
                    return {**base, "choices": [c], **x}

                parts = [ch({"role": "assistant", "content": ""})]
                if deltas is not None:
                    # sequenza di delta dettata dal test (nomi e argomenti divisi o intercalati come li
                    # manda un motore reale); il messaggio non-stream resta quello della policy
                    for delta in deltas:
                        delta = dict(delta)
                        spec = delta.pop("_probs", None)
                        reported = (probs_entries(spec, post_sampling=eng.probs_shape == "post_sampling")
                                    if spec and body.get("logprobs") and not eng.ignore_logprobs else [])
                        parts.append(ch(delta, completion_probabilities=reported) if reported and native
                                     else ch(delta, choice={"logprobs": {"content": reported}}) if reported
                                     else ch(delta))
                else:
                    text = msg.get("content") or ""
                    per_token = bool(entries) and "".join(str(e.get("token") or "") for e in entries) == text
                    for key in ("reasoning_content", "content"):
                        t = msg.get(key) or ""
                        if key == "content" and per_token:
                            # one chunk per token, with that token's probabilities, as a real engine does
                            for e in entries:
                                tok = str(e.get("token") or "")
                                if native:
                                    parts.append(ch({"content": tok}, completion_probabilities=[e]))
                                else:
                                    parts.append(ch({"content": tok},
                                                    choice={"logprobs": {"content": [e]}}))
                            continue
                        for i in range(0, len(t), 10):
                            parts.append(ch({key: t[i:i + 10]}))
                    for i, c in enumerate(msg.get("tool_calls") or []):
                        parts.append(ch({"tool_calls": [{"index": i, "id": c["id"], "type": "function",
                                                         "function": {"name": c["function"]["name"],
                                                                      "arguments": ""}}]}))
                        a = c["function"]["arguments"]
                        for k in range(0, len(a), 7):
                            parts.append(ch({"tool_calls": [{"index": i, "function": {"arguments": a[k:k + 7]}}]}))
                    if entries and not per_token:
                        # tokens that do not line up with the published text: the whole block at the end,
                        # which is what the proxy's alignment fallback has to cope with
                        parts.append(ch({}, completion_probabilities=entries) if native
                                     else ch({}, choice={"logprobs": {"content": entries}}))
                parts.append(ch({}, r["choices"][0]["finish_reason"], usage=r["usage"], timings=r["timings"]))
                if cut:
                    # un motore che smette di parlare a metà: niente pezzo finale, niente [DONE]. Il proxy
                    # deve accorgersi che la risposta è incompleta invece di pubblicarla come riuscita.
                    parts = parts[:-1]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for pi, p in enumerate(parts):
                        self.wfile.write(b"data: " + json.dumps(p).encode() + b"\n\n")
                        self.wfile.flush()
                        if slow:
                            time.sleep(slow)
                        if reset and reset_after is not None and pi >= reset_after:
                            # a connection RESET in the middle of the generation, not an orderly EOF: the
                            # reader gets ECONNRESET, which is a failure of the ENGINE and not a client
                            # that went away (second review, functional HIGH). Positional: `parts.index(p)`
                            # returned the FIRST equal chunk, so two identical deltas moved the reset past
                            # `stop` and the test proved nothing (third review, test strength).
                            eng.resets += 1
                            try:
                                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                                           struct.pack("ii", 1, 0))
                            except OSError:
                                pass
                            self.close_connection = True
                            try:
                                self.connection.close()
                            except OSError:
                                pass
                            return
                    if not cut:
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                except ConnectionError:   # Windows: ConnectionAbortedError (WinError 10053) too
                    eng.cancelled += 1
                self.close_connection = True

        self.srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return "http://127.0.0.1:%d" % self.srv.server_address[1]

    def stop(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()


class FakeRouter:
    """llama-server in router mode (0.3.7, issue #12), as verified on llama.cpp b11723: several models, each one a
    child FakeEngine(flavor="llama") started on load and stopped on unload (its in-memory state is lost), slot files
    shared by all models (the real engine restores another model's file without complaining).

    - GET /props without model: the router's own props (role router, n_ctx 0); GET /props|/slots with ?model=;
      POST bodies carry "model"; missing -> 400 "model name is missing from the request".
    - autoload: on by default, `?autoload=false` (GET and POST) -> 400 "model is not loaded".
    - GET /models (= /v1/models): status.value unloaded|loaded, status.args with --ctx-size/--slot-save-path,
      meta.n_ctx when loaded; `context_length` is the preset value (`preset_ctx`), which can differ from the real slot
      n_ctx (the real server caps -c to the training context).
    - POST /models/load|unload {"model"}; `fail` = models whose load fails (status failed, 503 on autoload).
    - models_max: loading one more model unloads the least recently used one.
    """

    def __init__(self, models: dict, slot_save: bool = True, cpt: float = 3.5, policy=None, preset_ctx=None,
                 fail=(), models_max: int = 0, strict_window: bool = False, counter=None):
        self.n_ctx = dict(models)                 # model id -> real slot n_ctx
        self.preset_ctx = dict(preset_ctx or models)
        self.slot_save, self.cpt, self.policy = slot_save, cpt, policy
        self.fail, self.models_max = set(fail), models_max
        self.strict_window, self.counter = strict_window, counter
        self.children: dict[str, FakeEngine] = {}
        self.urls: dict[str, str] = {}
        self.failed: set = set()
        self.files: dict[str, str] = {}           # shared slot directory
        self.saved_by: dict[str, str] = {}        # file -> model that saved it (engine side)
        self.restores: list = []                  # (model, file, saved_by)
        self.loads: list = []                     # models loaded, in order
        self.calls: list = []                     # (method, path, model)
        self.chats: list = []                     # (model, body)
        self.lru: list = []
        self.load_delay: float | dict = 0         # seconds per load (or model -> seconds), see load()
        self.loading: set = set()
        self.bytes_per_token: dict = {}           # model -> n_written per saved token (default: the child's own)
        self.srv = None
        self.mu = threading.RLock()

    # ---- model lifecycle ----
    def load(self, mid: str) -> str | None:
        """-> error message or None. `load_delay` = seconds a load takes (status "loading" meanwhile)."""
        with self.mu:
            if mid in self.children:
                return None
            if mid in self.fail:
                self.failed.add(mid)
                return "model %s failed to load" % mid
            delay = self.load_delay.get(mid, 0) if isinstance(self.load_delay, dict) else self.load_delay
            if delay:
                self.loading.add(mid)
        if delay:
            time.sleep(delay)
        with self.mu:
            self.loading.discard(mid)
            if mid in self.children:
                return None
            if self.models_max and len(self.children) >= self.models_max:
                self.unload(self.lru[0])
            ch = FakeEngine(policy=self.policy, cpt=self.cpt, flavor="llama", slot_save=self.slot_save,
                            n_ctx=self.n_ctx[mid])
            ch.files = self.files
            ch.strict_window, ch.counter = self.strict_window, self.counter
            self.urls[mid] = ch.start(0)
            self.children[mid] = ch
            self.failed.discard(mid)
            self.loads.append(mid)
            self.lru.append(mid)
            return None

    def unload(self, mid: str) -> bool:
        with self.mu:
            ch = self.children.pop(mid, None)
            if ch is None:
                return False
            ch.stop()
            self.urls.pop(mid, None)
            if mid in self.lru:
                self.lru.remove(mid)
            return True

    def touch(self, mid: str):
        with self.mu:
            if mid in self.lru:
                self.lru.remove(mid)
                self.lru.append(mid)

    def entry(self, mid: str) -> dict:
        args = ["llama-server", "--port", "0", "--alias", mid, "--ctx-size", str(self.preset_ctx[mid]),
                "--parallel", "1"] + (["--slot-save-path", "/slots"] if self.slot_save else [])
        st = {"value": "loaded" if mid in self.children else "loading" if mid in self.loading else "unloaded",
              "args": args}
        if mid in self.failed:
            st.update(failed=True, exit_code=1)
        e = {"id": mid, "aliases": [], "object": "model", "owned_by": "llamacpp", "status": st,
             "context_length": self.preset_ctx[mid]}
        if mid in self.children:
            e["meta"] = {"n_ctx": self.n_ctx[mid], "n_ctx_train": self.n_ctx[mid]}
        return e

    def start(self, port: int = 0):
        rt = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, st, obj, ctype="application/json"):
                d = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                self.send_response(st)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(d)))
                self.end_headers()
                self.wfile.write(d)

            def _err(self, st, msg):
                return self._send(st, {"error": {"code": st, "message": msg, "type": "invalid_request_error"}})

            def _route(self, method, path, query, model, body: bytes | None):
                rt.calls.append((method, path, model))
                if not model:
                    return self._err(400, "model name is missing from the request")
                if model not in rt.n_ctx:
                    return self._err(400, "model '%s' not found" % model)
                if model not in rt.children:
                    if (query.get("autoload") or ["true"])[0] == "false":
                        return self._err(400, "model is not loaded")
                    err = rt.load(model)
                    if err:
                        return self._send(503, {"error": {"code": 503, "message": err, "type": "unavailable_error"}})
                rt.touch(model)
                if method == "POST" and path.startswith("/slots/"):
                    action = (query.get("action") or [""])[0]
                    fn = json.loads(body or b"{}").get("filename")
                    if action == "save":
                        rt.saved_by[fn] = model
                    elif action == "restore" and fn in rt.files:
                        rt.restores.append((model, fn, rt.saved_by.get(fn)))
                if method == "POST" and path.startswith("/v1/chat"):
                    rt.chats.append((model, json.loads(body or b"{}")))
                q = [(k, v) for k, vs in query.items() for v in vs if k not in ("model", "autoload")]
                url = rt.urls[model] + path + ("?" + urllib.parse.urlencode(q) if q else "")
                req = urllib.request.Request(url, data=body, method=method,
                                             headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=60) as r:
                        st, ctype, data = r.status, r.headers.get("Content-Type") or "application/json", r.read()
                except urllib.error.HTTPError as e:
                    st, ctype, data = e.code, "application/json", e.read()
                if method == "POST" and path.startswith("/slots/") and st == 200 \
                        and (query.get("action") or [""])[0] == "save" and model in rt.bytes_per_token:
                    d = json.loads(data)
                    d["n_written"] = int(d.get("n_saved") or 0) * rt.bytes_per_token[model]
                    data = json.dumps(d).encode()
                self.send_response(st)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                if ctype.startswith("text/event-stream"):
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(u.query)
                model = (query.get("model") or [None])[0]
                if u.path == "/health":
                    return self._send(200, {"status": "ok"})
                if u.path in ("/models", "/v1/models"):
                    with rt.mu:
                        return self._send(200, {"object": "list", "data": [rt.entry(m) for m in rt.n_ctx]})
                if u.path == "/props" and not model:
                    return self._send(200, {"role": "router", "max_instances": rt.models_max or 4,
                                            "models_autoload": True, "model_alias": "llama-server",
                                            "model_path": "none",
                                            "default_generation_settings": {"params": None, "n_ctx": 0}})
                if u.path in ("/props", "/slots", "/metrics"):
                    return self._route("GET", u.path, query, model, None)
                return self._err(404, "File Not Found")

            def do_POST(self):
                u = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(u.query)
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {}
                model = body.get("model") if isinstance(body, dict) else None
                if u.path == "/models/load":
                    if model not in rt.n_ctx:
                        return self._send(404, {"error": {"code": 404, "message": "File Not Found"}})
                    if model in rt.children:
                        return self._err(400, "model is already running")
                    err = rt.load(model)
                    return self._send(200, {"success": True}) if not err else self._err(500, err)
                if u.path == "/models/unload":
                    return self._send(200, {"success": True}) if rt.unload(model) else \
                        self._err(400, "model is not running")
                return self._route("POST", u.path, query, model, raw)

        self.srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return "http://127.0.0.1:%d" % self.srv.server_address[1]

    def stop(self):
        for m in list(self.children):
            self.unload(m)
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()


if __name__ == "__main__":
    # Stand-alone fake engine for smoke tests:  python3 -m ctxproxy.fake_engine --port 18095
    import argparse
    ap = argparse.ArgumentParser(description="fake OpenAI-compatible engine (Strata stand-in) for smoke tests")
    ap.add_argument("--port", type=int, default=18095)
    ap.add_argument("--flavor", choices=["strata", "strata-poly", "llama", "ds4", "openai", "router", "ollama",
                                          "lmstudio"],
                    default="strata",
                    help="engine to imitate (llama = llama-server with --slot-save-path; router = llama-server in "
                         "router mode, see --models)")
    ap.add_argument("--reject-empty-save", action="store_true",
                    help="Strata 0.2.x: expose /slots and reject saving an empty session with HTTP 400")
    ap.add_argument("--n-ctx", type=int, default=131072)
    ap.add_argument("--models", default="big=65536,small=16384",
                    help="router flavor: model=n_ctx,... (each model a llama-server, loaded on demand)")
    ap.add_argument("--no-slot-save", action="store_true", help="llama flavor: as if started without --slot-save-path")
    ap.add_argument("--active-models", default="",
                    help="Strata one-active-model mode: model=n_ctx,... (switched by each request's model field)")
    a = ap.parse_args()
    if a.flavor == "router":
        ms = {k: int(v) for k, v in (p.split("=", 1) for p in a.models.split(",") if p)}
        url = FakeRouter(ms, slot_save=not a.no_slot_save).start(a.port)
    else:
        models = ({k: int(v) for k, v in (p.split("=", 1) for p in a.active_models.split(",") if p)}
                  if a.flavor == "strata" and a.active_models else None)
        url = FakeEngine(flavor=a.flavor, n_ctx=a.n_ctx, slot_save=not a.no_slot_save,
                         reject_empty_save=a.reject_empty_save, models=models).start(a.port)
    print("[fake-engine] listening on %s" % url, flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
