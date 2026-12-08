# Author: Maurizio Verde — LastReload
"""Motori dietro al proxy: che cosa sa fare ciascuno (docs/dev-notes/ENGINES-RESULT.md).

Il proxy è nato davanti a Strata; qui si descrive il motore e lo si riconosce all'avvio:

  kind          strata | llama.cpp | openai (generico OpenAI-compatibile, anche online)
  slot_save     salvataggio/ripristino della sessione su file (POST /slots/{id}?action=save|restore)
  slot_id       slot usato (llama-server con --parallel N: il proxy fissa `id_slot` nelle richieste)
  status        stato del motore normalizzato nella forma di /v1/status di Strata:
                {"loaded", "started", "activity": {"requests", "in_flight"}}
                - Strata: /v1/status così com'è;
                - llama-server: /slots (id_task dello slot = contatore richieste, is_processing = in corso);
  tokenize      conteggio token esatto lato motore (POST /tokenize di llama-server)
  n_ctx         finestra di contesto (da /props o /slots; Strata: dalla configurazione)

ds4-server (https://github.com/antirez/ds4): niente /v1/status, /props, /slots, /tokenize; si riconosce da
`GET /v1/models`, i cui modelli hanno `owned_by: "ds4.c"` e `context_length` (= --ctx). Salva da solo lo stato su
disco (`--kv-disk-dir`, checkpoint per prefisso di testo) e ricorda il testo esatto delle tool call per id
(«exact DSML tool replay»): il proxy quindi non salva né archivia stato (slot_save spento) e non accorcia gli
argomenti delle chiamate (`mask_tool_args`), perché ds4 rimetterebbe nel prompt il testo originale preso per id.

Rilevamento (`detect`): /v1/status con `activity` -> Strata; /v1/models con `owned_by` "ds4.c" -> ds4;
/props con `default_generation_settings` ->
llama.cpp (salvataggi attivi se il server è partito con --slot-save-path: lo si prova con un'azione non valida,
che risponde 400 "Invalid action" se i salvataggi ci sono e 501 se mancano, senza toccare lo slot); altrimenti
OpenAI generico. `engine` in configurazione forza il tipo (auto = rileva).

`apply` spegne con un avviso le funzioni che richiedono i salvataggi quando il motore non li ha
(slot_save, mask_anchor, autosave/autorestore, seal_experimental, kv_archive) e, con llama.cpp, prende la finestra
da n_ctx se non è stata scritta in configurazione (scalando le soglie di serie, pensate per 128K).
"""
from __future__ import annotations

import dataclasses
import json
import os
import urllib.parse
from typing import Any

from .savedstate import FEATURES

KINDS = ("strata", "llama.cpp", "ds4", "openai")
ALIASES = {"llama": "llama.cpp", "llamacpp": "llama.cpp", "llama-server": "llama.cpp", "llama_cpp": "llama.cpp",
           "ds4-server": "ds4", "ds4.c": "ds4", "dwarfstar": "ds4",
           "generic": "openai", "generic-openai": "openai", "openai-compatible": "openai", "online": "openai"}
# funzioni che vivono di file di sessione del motore
NEEDS_SLOTS = FEATURES
# soglie di serie pensate per la finestra di Strata (131072): con una finestra più piccola si scalano (se non
# scritte in configurazione)
SCALED = ("mask_trigger", "mask_target", "keep_recent_tokens", "min_batch_tokens", "tail_max", "reserve",
          "default_response", "notes_max_tokens", "anchor_min_tokens", "autosave_min_tokens", "autorestore_min_gain",
          "pins_max_tokens", "recall_struct_max_tokens", "auto_recall_max_tokens",
          "response_floor")
# Id-recall is capped by remaining window space at delivery, not a fixed fraction of the engine window.
# Keep its configured per-result ceiling (including for router/generic-engine context changes).
BASE_WINDOW = 131072
# floors when scaling down (small windows): below these a recall result or a handoff note is too short to be useful
SCALED_MIN = {"recall_struct_max_tokens": 1024, "notes_max_tokens": 1024,
              "default_response": 1024, "auto_recall_max_tokens": 512, "pins_max_tokens": 512}
# 0.3.0: finestra minima del motore. Sotto 16K il proxy non parte (8K provato dal vivo una sola volta, dopo la
# correzione della recall: escluso finché non è provato su più corse). Consigliata >= 32K.
MIN_WINDOW = 16384
RECOMMENDED_WINDOW = 32768
# solo per sviluppo (test interni, prove su finestre piccole): non documentata nel README
ALLOW_SMALL_WINDOW_ENV = "MNEMONIC_PROXY_ALLOW_SMALL_WINDOW"


def small_window_allowed() -> bool:
    return os.environ.get(ALLOW_SMALL_WINDOW_ENV, "").strip().lower() in ("1", "true", "yes")


ENGINE_FIX = ("restart the engine with a bigger window, e.g. `llama-server ... -c %d` or `ds4-server ... --ctx %d`"
              % (RECOMMENDED_WINDOW, RECOMMENDED_WINDOW))


def window_problems(cfg, engine: Engine | None, explicit=()) -> list[tuple[str, str]]:
    """Finestre sotto il minimo -> [(evidence, fix)]: `window` scritta in configurazione e n_ctx del motore.
    Vuota se tutto va bene o se MNEMONIC_PROXY_ALLOW_SMALL_WINDOW=1."""
    if small_window_allowed():
        return []
    out = []
    w = int(getattr(cfg, "window", 0) or 0)
    if "window" in set(explicit or ()) and w and w < MIN_WINDOW:
        out.append(("config window=%d: the minimum is %d tokens, recommended %d or more"
                    % (w, MIN_WINDOW, RECOMMENDED_WINDOW),
                    "remove \"window\" from the config (it is read from the engine) or set it to %d or more; "
                    "the engine window must be at least as big: %s" % (MIN_WINDOW, ENGINE_FIX)))
    n = int(getattr(engine, "n_ctx", 0) or 0) if engine is not None else 0
    if n and n < MIN_WINDOW:
        fix = ENGINE_FIX
        if getattr(engine, "flavor", None):       # 0.3.8: Ollama / LM Studio
            from .enginectx import fix_text
            fix = fix_text(engine.flavor, RECOMMENDED_WINDOW)
        out.append(("engine window n_ctx=%d: the minimum is %d tokens, recommended %d or more"
                    % (n, MIN_WINDOW, RECOMMENDED_WINDOW), fix))
    return out


@dataclasses.dataclass
class Engine:
    kind: str = "strata"
    slot_save: bool = True
    slot_id: int = 0
    status_kind: str | None = "strata"   # strata | llama.cpp | None
    tokenize: bool = False
    n_ctx: int | None = None
    model: str | None = None
    detected: bool = False                # True = rilevato dagli endpoint, False = forzato/di serie
    notes: list = dataclasses.field(default_factory=list)
    router: bool = False                  # 0.3.7: llama-server in router mode (router.py)
    router_state: Any = dataclasses.field(default=None, repr=False, compare=False)   # router.Router
    flavor: str | None = None             # 0.3.8: generic engine that tells its context: ollama | lmstudio
    ctx_state: Any = dataclasses.field(default=None, repr=False, compare=False)      # enginectx.GenericWindow
    # 0.3.23 automatic configuration (autoconfig.py), all from endpoints the proxy already calls:
    version: str | None = None            # Strata /v1/status "engine", llama-server /props "build_info"
    parallel: int = 0                     # requests served at once (> 1: the engine refuses save/restore)
    upstream: str = ""                    # the --upstream URL, to tell a local engine from a remote one
    machine: dict = dataclasses.field(default_factory=dict, repr=False, compare=False)  # Strata: machine/vram
    # 0.3.24: where the data folder comes from (autoconfig.origin): fresh | auto | earlier, with its reason.
    # Only an "earlier" folder keeps the automatic choices unapplied, as an upgrade must.
    data_origin: str = ""
    data_origin_why: str = ""
    # 0.3.39 uncertainty alarm (uncertain.py): may this engine be asked for the token probabilities?
    #   "oai"  = logprobs / top_logprobs on /v1/chat/completions (documented: OpenAI, llama.cpp #10783)
    #   "none" = not documented for this engine: the proxy does not ask
    #   ""     = not decided yet (apply() decides, from the engine kind and twin_uncertain_logprobs)
    logprobs: str = ""

    # il contatore richieste di llama-server (id_task) cresce di più di 1 per richiesta: va riletto dopo
    @property
    def counter_after_call(self) -> bool:
        return self.status_kind == "llama.cpp"

    def summary(self) -> dict:
        d = {"kind": self.kind, "slot_save": self.slot_save, "slot_id": self.slot_id, "status": self.status_kind,
             "tokenize": self.tokenize, "n_ctx": self.n_ctx, "model": self.model, "detected": self.detected,
             "notes": self.notes}
        if self.router:            # only in router mode: the other engines keep their summary unchanged
            d["router"] = self.router_state.summary() if self.router_state is not None else True
        if self.flavor:            # only Ollama / LM Studio (0.3.8)
            d["flavor"] = self.flavor
        if self.version:           # 0.3.23: only when the engine reports it
            d["version"] = self.version
        if self.logprobs:          # 0.3.39: only when the uncertainty alarm has asked the question
            d["logprobs"] = self.logprobs
        return d


def norm_kind(k: str | None) -> str:
    k = (k or "auto").strip().lower()
    k = ALIASES.get(k, k)
    if k not in KINDS + ("auto",):
        raise ValueError("engine sconosciuto %r (strata | llama.cpp | openai | auto)" % k)
    return k


def _get_json(up, path):
    try:
        st, _, data = up.raw("GET", path)
        if st != 200:
            return None
        return json.loads(data)
    except Exception:  # noqa: BLE001
        return None


def _slots_enabled(up, slot_id: int) -> bool | None:
    """llama-server: prova un'azione non valida. 400 'Invalid action' = salvataggi attivi; 501 = server senza
    --slot-save-path. Lo slot non viene toccato. None = non si sa."""
    try:
        st, _, data = up.raw("POST", "/slots/%d?action=ctxproxy-probe" % slot_id, b"{}")
    except Exception:  # noqa: BLE001
        return None
    if st == 501:
        return False
    if st == 400 and b"action" in data.lower():
        return True
    if st in (404, 405):
        return False
    return None


def detect(up, forced: str | None = "auto", slot_id: int = 0) -> Engine:
    """Riconosce il motore dietro `up` (Upstream). Con `forced` diverso da auto prova solo quel tipo, ma legge
    comunque n_ctx/salvataggi se gli endpoint rispondono. 0.3.23: annota anche l'URL del motore (locale o
    remoto), la sua versione e quante richieste serve in parallelo, per la configurazione automatica."""
    e = _detect(up, forced, slot_id)
    e.upstream = str(getattr(up, "base", "") or "")
    return e


def _detect(up, forced: str | None = "auto", slot_id: int = 0) -> Engine:
    """Riconosce il motore dietro `up` (Upstream). Con `forced` diverso da auto prova solo quel tipo, ma legge
    comunque n_ctx/salvataggi se gli endpoint rispondono."""
    kind = norm_kind(forced)
    s = _get_json(up, "/v1/status") if kind in ("auto", "strata") else None
    if kind == "strata" or (kind == "auto" and isinstance(s, dict) and ("activity" in s or s.get("service") ==
                                                                          "strata")):
        # No SAVE probe and no invalid-action probe here.  PolyStrata's
        # slot_action() rejects an unknown action with HTTP 400 before it
        # reaches the engine; that answer cannot distinguish strata from
        # strata-poly, whose SAVE/RESTORE commands are unsupported.
        e = Engine("strata", slot_save=True, slot_id=slot_id, status_kind="strata", detected=kind == "auto")
        if s is None:
            e.notes.append("/v1/status does not answer (engine down or unreachable)")
        else:
            e.model = s.get("model") or s.get("active_model") or None
            # Strata espone la finestra in context (native = max_positions = --max-context): la finestra
            # del motore viene letta qui, come llama.cpp la legge da /slots
            ctx = s.get("context")
            if isinstance(ctx, dict):
                e.n_ctx = int(ctx.get("native") or ctx.get("max_positions") or 0) or None
            # 0.3.23: la versione del motore e la concorrenza sono già in /v1/status (serve/server.py di Strata:
            # "engine" = info["version"]; "concurrency" = batch slots). Con più di uno slot Strata rifiuta
            # save/restore con 501, quindi la configurazione automatica non accende lo stato salvato.
            ver = s.get("engine")
            if isinstance(ver, (str, int, float)) and str(ver).strip():
                e.version = str(ver).strip()
            conc = s.get("concurrency")
            if isinstance(conc, dict):
                e.parallel = max(int(conc.get("serving") or 0), int(conc.get("requested") or 0))
            # VRAM/RAM che il motore riferisce già: nessuno strumento esterno, nessuna richiesta in più
            mach = s.get("machine")
            if isinstance(mach, dict):
                e.machine = mach
        return e
    models = _get_json(up, "/v1/models") if kind in ("auto", "ds4") else None
    ds4_models = [m for m in (models or {}).get("data") or [] if isinstance(m, dict)
                  and m.get("owned_by") == "ds4.c"] if isinstance(models, dict) else []
    if kind == "ds4" or (kind == "auto" and ds4_models):
        e = Engine("ds4", slot_save=False, slot_id=slot_id, status_kind=None, detected=kind == "auto")
        if ds4_models:
            m0 = ds4_models[0]
            e.model = m0.get("name") or m0.get("id")
            e.n_ctx = int(m0.get("context_length") or 0) or None
        else:
            e.notes.append("/v1/models does not answer like ds4-server (engine down or unreachable)")
        return e
    props = _get_json(up, "/props") if kind in ("auto", "llama.cpp") else None
    if kind in ("auto", "llama.cpp") and isinstance(props, dict):
        from .router import detect_router, is_router_props, list_models
        if is_router_props(props) and list_models(up) is not None:
            return detect_router(up, slot_id, detected=kind == "auto")
    if kind == "llama.cpp" or (kind == "auto" and isinstance(props, dict) and "default_generation_settings" in props):
        e = Engine("llama.cpp", slot_save=False, slot_id=slot_id, status_kind="llama.cpp", tokenize=True,
                   detected=kind == "auto")
        props = props or {}
        e.model = os.path.basename(str(props.get("model_path") or "")) or None
        # 0.3.23: llama-server tells its build in /props ("build_info"), e.g. "6123 (abc1234)"
        bi = props.get("build_info")
        if isinstance(bi, str) and bi.strip():
            e.version = bi.strip()
        total = props.get("total_slots")
        if isinstance(total, int) and total > 0:
            e.parallel = total
        slots = _get_json(up, "/slots")
        if isinstance(slots, list):
            mine = next((x for x in slots if x.get("id") == slot_id), None)
            if mine is None:
                e.notes.append("slot %d is missing (slots: %s)" % (slot_id, [x.get("id") for x in slots]))
            else:
                e.n_ctx = int(mine.get("n_ctx") or 0) or None
            if len(slots) > 1:
                e.notes.append("%d slots (--parallel): the proxy pins id_slot=%d on every request"
                               % (len(slots), slot_id))
        else:
            e.status_kind = None
            e.notes.append("/slots not available (server started with --no-slots): no engine state")
        if e.n_ctx is None:
            dgs = props.get("default_generation_settings") or {}
            e.n_ctx = int(dgs.get("n_ctx") or 0) or None
        en = _slots_enabled(up, slot_id)
        e.slot_save = bool(en) and e.status_kind is not None
        if en is False:
            e.notes.append("saves are off: start llama-server with --slot-save-path DIR")
        return e
    e = Engine("openai", slot_save=False, slot_id=slot_id, status_kind=None, detected=kind == "auto")
    # 0.3.8: Ollama / LM Studio expose the context they run with (enginectx.py); other generic engines: unchanged
    from .enginectx import NAME, detect_flavor, loaded_contexts, pick
    fl = detect_flavor(up)
    if fl:
        e.flavor = fl
        ctxs = loaded_contexts(up, fl)
        e.model, n = pick(ctxs or {}, None)
        e.n_ctx = n or None
        if ctxs is None:
            e.notes.append("%s: runtime model information unavailable; loaded state and context unknown" % NAME[fl])
        elif not ctxs:
            e.notes.append("%s: no model loaded, its context is read before the first request" % NAME[fl])
        elif not n:
            e.notes.append("%s: model loaded, context not reported" % NAME[fl])
    return e


def normalize_status(engine: Engine | None, up) -> dict | None:
    """Stato del motore nella forma di /v1/status di Strata (la usano Tracker e Archiver)."""
    if engine is None or engine.status_kind == "strata":
        return _get_json(up, "/v1/status")
    if engine.status_kind == "llama.cpp" and engine.router:
        # router: the slot of the current model, without loading it (autoload=false). Not loaded -> loaded False;
        # started = model + load generation, so a model switch or a reload drops the "warm cache" state
        r, m = engine.router_state, getattr(up, "router_model", None)
        if r is None or not m:
            return None
        from .router import q
        slots = _get_json(up, "/slots?model=%s&autoload=false" % q(m))
        mine = next((x for x in slots if isinstance(x, dict) and x.get("id") == engine.slot_id), None) \
            if isinstance(slots, list) else None
        if mine is None:
            return {"service": "llama.cpp", "loaded": False, "started": r.started(m),
                    "activity": {"requests": None, "in_flight": 0, "n_prompt_tokens": None}}
        return {"service": "llama.cpp", "loaded": True, "started": r.started(m),
                "activity": {"requests": mine.get("id_task"), "in_flight": int(bool(mine.get("is_processing"))),
                             "n_prompt_tokens": mine.get("n_prompt_tokens")}}
    if engine.status_kind == "llama.cpp":
        slots = _get_json(up, "/slots")
        if not isinstance(slots, list):
            return None
        mine = next((x for x in slots if x.get("id") == engine.slot_id), None)
        if mine is None:
            return None
        return {"service": "llama.cpp", "loaded": True, "started": None,
                "activity": {"requests": mine.get("id_task"), "in_flight": int(bool(mine.get("is_processing"))),
                             "n_prompt_tokens": mine.get("n_prompt_tokens")}}
    return None


def budget_adjustments(cfg) -> list[tuple[str, int, int]]:
    """Startup/check policy for oversized budgets; unset defaults have already scaled."""
    w = int(cfg.window or 0)
    if w <= 0:
        return []
    caps = {"response_floor": w // 4, "notes_max_tokens": w // 4}
    if cfg.mask_anchor and w < BASE_WINDOW:
        caps["anchor_min_tokens"] = max(64, int(24000 * w / BASE_WINDOW))
    return [(field, int(getattr(cfg, field)), cap) for field, cap in caps.items()
            if int(getattr(cfg, field) or 0) > cap]


def _scale(cfg, explicit, ratio: float) -> dict:
    """Scale the window-sized thresholds the user did not write by `ratio`. -> {field: new value}.

    Lifted out of `apply` in 0.3.24 so the two callers — a window read from the engine and a window written
    in the config for an engine that reports none — compute it in exactly one place.
    """
    scaled = {}
    for f in SCALED:
        if f in explicit or not hasattr(cfg, f):
            continue
        v = getattr(cfg, f)
        if isinstance(v, int) and v > 0:
            nv = max(64, SCALED_MIN.get(f, 0) if ratio < 1 else 0, int(v * ratio))
            nv = min(nv, v) if ratio < 1 else nv
            if nv != v:
                setattr(cfg, f, nv)
                scaled[f] = nv
    return scaled


def apply(cfg, engine: Engine, journal=None, explicit: set | None = None, log=print) -> list[str]:
    """Adatta la configurazione al motore: spegne le funzioni senza supporto, finestra da n_ctx. -> avvisi."""
    explicit = set(explicit or ())
    warn = []
    if not engine.slot_save:
        off = [f for f in NEEDS_SLOTS if getattr(cfg, f, False) and (f != "autorestore" or cfg.autosave)]
        for f in NEEDS_SLOTS:
            if getattr(cfg, f, False):
                setattr(cfg, f, False)
        if off:
            warn.append("engine %s has no saved-state support: disabled %s" % (engine.kind, ", ".join(off)))
    if engine.kind == "ds4" and getattr(cfg, "mask_tool_args", False) and getattr(cfg, "ds4_exact_tool_replay", True):
        # ds4 rimette nel prompt il testo campionato della chiamata, preso per id: gli argomenti accorciati dal
        # proxy non arriverebbero al modello (nessun risparmio) ma il proxy li conterebbe come risparmiati
        cfg.mask_tool_args = False
        warn.append("engine ds4 replays sampled tool calls by id: disabled mask_tool_args (set "
                    "ds4_exact_tool_replay=false only if ds4-server runs with --disable-exact-dsml-tool-replay)")
    # 0.3.27: no tool_choice on the handoff notes request by default, on any engine. With "none" both Strata
    # (serve/server.py) and llama-server (measured through Unsloth: an 11,717-token prompt became 11,462 and was read
    # again, 13.2 s instead of 1.5 s) drop the tools from the template, so the whole segment would be read again
    # before the notes. A model that still answers with a call is handled by the recovery in Manager.handoff_text.
    if str(getattr(cfg, "notes_tool_choice", "auto")) == "auto":
        cfg.notes_tool_choice = "keep"
    if engine.kind == "strata" and engine.n_ctx and cfg.window > engine.n_ctx and "window" in explicit:
        warn.append("config window %d exceeds engine n_ctx %d: using the engine window" % (cfg.window, engine.n_ctx))
        explicit.discard("window")
    if engine.n_ctx and "window" not in explicit and (engine.kind in ("llama.cpp", "ds4", "strata")
                                                     or getattr(engine, "flavor", None)) \
            and engine.n_ctx != cfg.window:
        ratio = engine.n_ctx / float(cfg.window or BASE_WINDOW)
        old = cfg.window
        cfg.window = engine.n_ctx
        scaled = _scale(cfg, explicit, ratio)
        warn.append("window from engine n_ctx: %d (was %d); thresholds scaled x%.3f" % (cfg.window, old, ratio))
        if journal is not None:
            journal.log("engine_window", window=cfg.window, was=old, scaled=scaled)
    elif "window" in explicit and 0 < int(cfg.window or 0) < BASE_WINDOW:
        # 0.3.24: a plain OpenAI-compatible engine reports no context, so `window` has to be written — and
        # until now the %d-sized defaults stayed behind it, so a 32K setup had to repeat every single
        # threshold by hand (examples/config.openai-32k.json, whose values ARE this scaling). Scale them
        # here exactly as the engine-n_ctx branch above, so `{"window": 32768}` is a complete 32K config.
        # 0.3.26: also when the engine does report an n_ctx bigger than the written window (Strata 0.2.13 with
        # 131072 and {"window": 32768}): the 131K thresholds stayed behind it (mask_trigger 80000 above the
        # window, reserve 8192) and every request switched segment.
        ratio = int(cfg.window) / float(BASE_WINDOW)
        scaled = _scale(cfg, explicit, ratio)
        if scaled:
            warn.append("window %d written in the config (%s); thresholds scaled x%.3f from the %d defaults"
                        % (cfg.window, "engine n_ctx %d" % engine.n_ctx if engine.n_ctx else "the engine reports none",
                           ratio, BASE_WINDOW))
            if journal is not None:
                journal.log("config_window", window=cfg.window, scaled=scaled)
    # una risposta minima che da sola riempie (quasi) la finestra fa scattare un cambio di segmento a ogni richiesta
    for field, was, value in budget_adjustments(cfg):
        setattr(cfg, field, value)
        warn.append("%s %d too large for window %d: lowered to %d" % (field, was, cfg.window, value))
    # 0.3.39 uncertainty alarm: the token probabilities are only asked of an engine whose documentation
    # defines logprobs/top_logprobs on /v1/chat/completions (OpenAI, llama.cpp #10783). On any other engine
    # the field could be refused, and a working turn must not be risked on a guess: the function stays off
    # and says why. `twin_uncertain_logprobs: "on"` asks anyway, `"off"` never asks.
    # The capability is decided ONLY when the alarm is on: with the feature off the proxy must describe
    # itself exactly as the release it is built on does, startup journal and `/v1/strata/engine` included.
    from . import uncertain
    mode = uncertain.normalize_mode(getattr(cfg, "twin_uncertain", ""))
    if mode:
        engine.logprobs = "oai" if uncertain.can_ask(
            engine.kind, getattr(cfg, "twin_uncertain_logprobs", "auto")) else "none"
    if mode and engine.logprobs != "oai":
        cfg.twin_uncertain = ""
        warn.append("engine %s does not document token probabilities on /v1/chat/completions: disabled "
                    "twin_uncertain (%s); set twin_uncertain_logprobs=\"on\" to ask it anyway"
                    % (engine.kind, mode))
        if journal is not None:
            journal.log("twin_uncertain_off", reason="engine_logprobs_undocumented", engine=engine.kind,
                        mode=mode, known=list(uncertain.ASK_KINDS),
                        note="the uncertainty alarm needs logprobs/top_logprobs on /v1/chat/completions")
    for w in warn:
        if log:
            log("[mnemonic-proxy] warning: " + w)
        if journal is not None:
            journal.log("engine_warning", message=w)
    if journal is not None:
        journal.log("engine", **engine.summary())
    return warn


def window_mismatch(cfg, engine: Engine | None, explicit=()) -> list[tuple[str, str]]:
    """0.3.8, Ollama / LM Studio only: config `window` bigger than the context the engine runs with -> [(evidence,
    fix)]. Those engines cut an over-long prompt in silence, so the proxy refuses to start (and `check` fails)."""
    if engine is None or not getattr(engine, "flavor", None) or "window" not in set(explicit or ()):
        return []
    n, w = int(engine.n_ctx or 0), int(getattr(cfg, "window", 0) or 0)
    if not n or w <= n:
        return []
    from .enginectx import NAME, fix_text
    return [("config window=%d > %s context %d (%s): prompts would be cut in silence by the engine"
             % (w, NAME[engine.flavor], n, engine.model or "loaded model"),
             "remove \"window\" from the config (it is read from the engine) or " + fix_text(engine.flavor, w))]


def generic_slack(cfg, engine: Engine, explicit=(), exact: bool = False) -> float | None:
    """0.3.8: generic engine (kind openai) and no exact tokenizer -> the window guard counts chars/3.5, measured up
    to ~10% under the real count: default slack GENERIC_SLACK unless the config sets it. -> new slack or None."""
    from .enginectx import GENERIC_SLACK
    if engine.kind != "openai" or exact or "window_estimate_slack" in set(explicit or ()):
        return None
    if float(getattr(cfg, "window_estimate_slack", 0.0) or 0.0) >= GENERIC_SLACK:
        return None
    return GENERIC_SLACK


def setup(cfg, up, journal=None, explicit=None, counter=None, log=print, decisions=None,
          machine=None, data_dir: str = "", origin=None, mark: bool = False) -> Engine:
    """All'avvio del server: rileva (o forza) il motore, lo collega all'Upstream, adatta la configurazione e, se
    chiesto e possibile, usa /tokenize del motore per contare i token.

    0.3.23: subito dopo `apply` sceglie i valori che dipendono dal motore e dalla macchina (autoconfig.py).
    `decisions`, se è una lista, raccoglie le scelte fatte (il banner d'avvio le stampa); `machine` evita di
    rileggere RAM/VRAM quando chi chiama le ha già lette.

    0.3.24: `origin` è la provenienza della cartella dati (`autoconfig.origin`), letta da chi chiama **prima**
    di creare la cartella o di scriverci; se manca viene letta qui. Solo una cartella "precedente" protegge le
    scelte come un aggiornamento; `mark` (solo il server) registra nella cartella appena creata che è nata con
    la configurazione automatica, così le scelte non cambiano al riavvio successivo."""
    eng = detect(up, getattr(cfg, "engine", "auto"), int(getattr(cfg, "slot_id", 0) or 0))
    if hasattr(up, "saved_state"):
        up.saved_state.bind(journal)  # breaker warnings have their own stderr sink
    if hasattr(up, "set_engine"):
        up.set_engine(eng, getattr(cfg, "slot_dir", "") or "")
    apply(cfg, eng, journal, explicit, log)
    from . import autoconfig
    mach = autoconfig.Machine.read(eng) if machine is None else machine
    where, why = autoconfig.origin(data_dir) if origin is None else origin
    eng.data_origin, eng.data_origin_why = where, why
    chosen = autoconfig.decide(cfg, eng, explicit or (), mach,
                               exact=bool(counter is not None and counter.exact),
                               existing=(where == autoconfig.ORIGIN_EARLIER))
    # a folder recognised as new, or one 0.3.23 created (recognised from its journal, no mark yet): record it,
    # so from now on the provenance never depends on the journal
    if mark and (where == autoconfig.ORIGIN_FRESH or (where == autoconfig.ORIGIN_AUTO
                                                       and not os.path.exists(autoconfig.mark_path(data_dir)))):
        if autoconfig.write_mark(data_dir, cfg, chosen):
            eng.data_origin = autoconfig.ORIGIN_AUTO
    if decisions is not None:
        decisions.extend(chosen)
    if journal is not None and chosen:
        journal.log("auto_config", machine=mach.summary(), data_folder=where,
                    decisions=[d.summary() for d in chosen if d.changed])
    if eng.kind == "openai":
        # 0.3.8: generic engines (Ollama, LM Studio, anything OpenAI-compatible): estimate slack and truncation
        # watch; for Ollama / LM Studio also the real context before every request
        from .enginectx import GenericWindow, TruncWatch
        sl = generic_slack(cfg, eng, explicit, bool(counter is not None and counter.exact))
        if sl is not None:
            cfg.window_estimate_slack = sl
            msg = ("no tokenizer: the window guard is estimated (chars/%.1f), slack %.2f; use --tokenizer for an "
                   "exact count" % (float(getattr(cfg, "chars_per_token", 3.5) or 3.5), sl))
            if log:
                log("[mnemonic-proxy] warning: " + msg)
            if journal is not None:
                journal.log("engine_warning", message=msg)
        up.truncwatch = TruncWatch(cfg, eng, journal, log)
        if eng.flavor:
            eng.ctx_state = GenericWindow(up, cfg, eng, journal, explicit, log)
    if eng.router:
        from .router import OWNERS_FILE, Router
        dd = getattr(cfg, "data_dir", "") or ""
        eng.router_state = Router(up, cfg, eng, journal, counter, explicit,
                                  os.path.join(dd, OWNERS_FILE) if dd else "")
        up.router = eng.router_state
    if counter is not None and getattr(cfg, "engine_tokenize", False) and eng.tokenize and not counter.exact:
        counter.tk = RemoteTokenizer(up)
        counter.kind = "exact:/tokenize"
    return eng


class RemoteTokenizer:
    """Tokenizer via POST /tokenize di llama-server, con l'interfaccia minima di `tokenizers` usata da
    TokenCounter (encode(text, add_special_tokens=False).ids). TokenCounter mette in cache i conteggi."""

    class _Enc:
        def __init__(self, ids):
            self.ids = ids

    def __init__(self, up):
        self.up = up

    def encode(self, text, add_special_tokens=False):
        body = {"content": text, "add_special": bool(add_special_tokens)}
        m = getattr(self.up, "router_model", None) or getattr(self.up, "profile_model", None)
        if m:                      # router/profile mode: the tokenizer of the current concrete model
            body["model"] = m
        st, _, data = self.up.raw("POST", "/tokenize", json.dumps(body, ensure_ascii=False).encode("utf-8"))
        if st != 200:
            raise RuntimeError("tokenize HTTP %d" % st)
        return self._Enc(json.loads(data).get("tokens") or [])


def slot_error_status(engine: Engine | None, action: str, status: int, body: bytes, slot_dir: str = "",
                      filename: str = "") -> int:
    """llama-server risponde 400 anche per un file mancante: lo si riporta a 404 (come Strata) se il file non c'è
    nella slot_dir, così autorestore lo segna come cancellato."""
    if engine is None or engine.kind != "llama.cpp" or action != "restore" or status != 400:
        return status
    if slot_dir and filename and not os.path.exists(os.path.join(slot_dir, filename)):
        return 404
    return status


# --- saved state is optional: the session folder, and what the user is told about it ------------------
# A user who followed the README thought `--slot-save-path` and a hand-made session folder were part of
# the setup (r/LocalLLM). They are not: the proxy creates the folder when it can, and says so.

LOCAL_HOSTS = ("", "127.0.0.1", "localhost", "::1", "[::1]", "0.0.0.0", "[::]", "::")

# the saved-state options that really produce a save; `autorestore` alone is inert, so it does not
# count as "saved state is on" (the same list `check` reports as "configured")
SAVE_PRODUCING = ("slot_save", "mask_anchor", "autosave", "seal_experimental", "kv_archive")

# what keeps working without saved state, and the single thing that does not
BASE_MODE = ("masking, the verbatim archive, `recall` and segments with handoff notes keep working; "
             "only the fast resume of a long session is lost")

# how to turn saved state on later, per engine: the engine flag plus the config fields
SAVED_STATE_LATER = {
    "strata": "optional, later: restart Strata with --slot-save-path DIR (Strata >= 0.1.40) and add "
              "\"slot_dir\": \"DIR\" to the config; the proxy then turns slot_save, mask_anchor and autosave "
              "on by itself (see `check --explain-config`)",
    "llama.cpp": "optional, later: restart llama-server with --slot-save-path DIR and add \"slot_dir\": \"DIR\" "
                 "to the config; the proxy then turns slot_save, mask_anchor and autosave on by itself "
                 "(see `check --explain-config`)",
}
SAVED_STATE_LATER_DEFAULT = ("optional, later: an engine that can write its KV state to disk "
                             "(llama-server or Strata >= 0.1.40 with --slot-save-path DIR), then "
                             "\"slot_dir\": \"DIR\" in the config and the proxy turns saved state on by itself")


def saved_state_later(kind: str | None) -> str:
    """One line telling how to enable saved state after the fact, for `kind`."""
    return SAVED_STATE_LATER.get(kind or "", SAVED_STATE_LATER_DEFAULT)


def upstream_is_local(url: str) -> bool:
    """True when `url` points at this host, so a path in the config is a path the proxy can see and create.
    An unparsable or hostless URL counts as local (the proxy is started next to its engine by default)."""
    try:
        host = (urllib.parse.urlsplit(url or "").hostname or "")
    except ValueError:
        return False
    return host.lower() in LOCAL_HOSTS


def mkdir_hint(path: str) -> str:
    if os.name == "nt":
        return "create it by hand: mkdir \"%s\"" % path
    return "create it by hand: mkdir -p %s" % path


def ensure_slot_dir(slot_dir: str, upstream: str = "") -> tuple[str, str]:
    """Create the engine's session folder if it is missing, so the user does not have to.

    Only when the engine runs on this host: with a remote engine the local path is not the engine's
    `--slot-save-path`, and creating an empty folder would hide that mismatch instead of reporting it.

    -> (outcome, detail):
         ""        nothing to do (no slot_dir configured)
         "exists"  it was already there
         "created" the proxy created it (with its parents)
         "remote"  not created: the engine is on another host
         "failed"  it could not be created; detail = the OS error
    """
    if not slot_dir:
        return "", ""
    if os.path.isdir(slot_dir):
        return "exists", ""
    if not upstream_is_local(upstream):
        return "remote", ""
    try:
        os.makedirs(slot_dir, exist_ok=True)
    except OSError as e:
        return "failed", str(e)
    return "created", ""
