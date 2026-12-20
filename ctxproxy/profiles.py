# Author: Maurizio Verde — LastReload
"""Per-model configuration profiles (issue #27).

A profile is selected from the request's concrete ``model`` id. Exact names win
over shell-style patterns. Every concrete model gets its own Proxy, token
counter/template, engine adapter, SQLite store and saved-state tracker. The
only shared objects are the journal, the slot-file ownership index and one
re-entrant lock (an engine with one active model must stay serialized).

Conversations are deliberately ISOLATED per concrete model. Switching models
starts (or resumes) that model's own accounting and archive; switching back
finds the earlier history. A pattern therefore never shares mutable runtime
state between the concrete ids it matches.
"""
from __future__ import annotations

import copy
import dataclasses
import fnmatch
import hashlib
import json
import os
import threading
import time

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .server import Proxy

from .core import Config, Journal, Store, TokenCounter
from .router import SlotOwners
from .upstream import Upstream
from .lifecycle import managed, managed_chat, managed_count

PROFILE_ONLY = {"tokenizer", "window_override", "engine_aliases"}
OWNERS_FILE = "profile-slot-models.json"


class ProfileError(Exception):
    def __init__(self, status: int, message: str, code: str = "model_profile_error"):
        super().__init__(message)
        self.status, self.message, self.code = status, message, code


def _error(error: ProfileError) -> tuple[int, dict, dict]:
    return error.status, {"error": {"message": error.message, "type": "invalid_request_error",
                                    "code": error.code}}, {}


def _pattern(name: str) -> bool:
    return any(c in name for c in "*?[")


def _path(value: str) -> str:
    return os.path.abspath(os.path.expanduser(value)) if value else value


@dataclasses.dataclass
class ProfileSpec:
    name: str
    values: dict
    base_raw: dict
    default_tokenizer: str | None
    counter: TokenCounter

    @property
    def pattern(self) -> bool:
        return _pattern(self.name)

    @property
    def tokenizer(self) -> str | None:
        return self.values.get("tokenizer", self.default_tokenizer) or None

    def matches(self, model: str) -> bool:
        return fnmatch.fnmatchcase(model, self.name)

    def raw_config(self) -> tuple[dict, set]:
        """Base config + profile overrides, and the fields considered explicit.

        A profile ``window`` is a fallback: an engine-reported context wins and
        scales unset thresholds, just as it does without profiles. Set
        ``window_override: true`` for the legacy explicit-window behaviour
        (an upper bound/override validated against the engine context).
        """
        raw = {k: v for k, v in self.base_raw.items() if k not in ("profiles", "default_profile")}
        raw.update({k: v for k, v in self.values.items() if k not in PROFILE_ONLY})
        for key in ("slot_dir", "kv_archive_dir"):
            if raw.get(key):
                raw[key] = _path(raw[key])
        explicit = set(raw)
        if "window" in self.values and not self.values.get("window_override", False):
            explicit.discard("window")
        # Defaults describe the built-in window, not an arbitrary fallback.
        # Establish proportional defaults first; engines.apply then scales from
        # this configured window to the selected model's actual context.
        from .engines import BASE_WINDOW, SCALED, SCALED_MIN
        defaults = Config()
        window = int(raw.get("window", defaults.window))
        ratio = window / float(BASE_WINDOW)
        if ratio != 1 and "window" not in explicit:
            # Explicit small windows are already scaled once by engines.apply (0.3.26).
            for field in SCALED:
                value = getattr(defaults, field, None)
                if field not in raw and isinstance(value, int) and value > 0:
                    scaled = max(64, SCALED_MIN.get(field, 0) if ratio < 1 else 0, int(value * ratio))
                    raw[field] = min(scaled, value) if ratio < 1 else scaled
        return raw, explicit

    def new_counter(self) -> TokenCounter:
        # Tokenizer and PackTemplate are immutable after startup. Caches and
        # calibration are per concrete model and must not be shared.
        tc = copy.copy(self.counter)
        tc._cache = {}
        tc.scale = 1.0
        return tc

    def summary(self) -> dict:
        raw, explicit = self.raw_config()
        cfg = Config.from_dict(raw)
        return {"profile": self.name, "pattern": self.pattern, "tokenizer": self.tokenizer or "estimated",
                "template": "pack" if self.counter.prompt_template else "builtin-qwen",
                "slot_dir": cfg.slot_dir, "window": cfg.window,
                "window_source": "override" if "window" in explicit else "engine when available, config fallback"}


def load_profiles(raw_cfg: dict, cfg: Config, default_tokenizer: str | None = None) -> tuple[list[ProfileSpec], str]:
    """Validate profile declarations and load every tokenizer/template eagerly.

    Eager loading makes a bad path or a missing [exact] dependency a startup /
    check error, never a silent estimated-count fallback on one model.
    """
    profiles = raw_cfg.get("profiles") or {}
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError("profiles must be a non-empty JSON object keyed by model name or pattern")
    fields = {f.name for f in dataclasses.fields(Config)}
    allowed = fields | PROFILE_ONLY
    specs = []
    for name, values in profiles.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("profile names must be non-empty model names or patterns")
        if not isinstance(values, dict):
            raise ValueError("profile %r must be a JSON object" % name)
        unknown = sorted(set(values) - allowed)
        if unknown:
            from .configkeys import describe
            raise ValueError("profile %r has unknown fields: %s" % (name, describe(unknown)))
        if "profiles" in values or "default_profile" in values:
            raise ValueError("profile %r cannot nest profiles/default_profile" % name)
        if "window_override" in values and not isinstance(values["window_override"], bool):
            raise ValueError("profile %r window_override must be true or false" % name)
        aliases = values.get("engine_aliases", [])
        if not isinstance(aliases, list) or any(not isinstance(a, str) or not a or a != a.strip() or _pattern(a)
                                                for a in aliases):
            raise ValueError("profile %r engine_aliases must be a list of non-empty literal model names "
                             "without surrounding whitespace" % name)
        if aliases and _pattern(name):
            raise ValueError("profile %r engine_aliases requires an exact profile, not a pattern" % name)
        tokenizer = values.get("tokenizer", default_tokenizer)
        if tokenizer is not None and not isinstance(tokenizer, str):
            raise ValueError("profile %r tokenizer must be a path string" % name)
        tokenizer = _path(tokenizer) if tokenizer else None
        values = dict(values)
        if tokenizer:
            values["tokenizer"] = tokenizer
        counter = TokenCounter(values.get("chars_per_token", cfg.chars_per_token), tokenizer,
                               template_tools_format=values.get("template_tools_format", cfg.template_tools_format))
        if tokenizer is not None and not counter.exact:
            raise ValueError("profile %r: cannot load tokenizer %s. Install 'mnemonic-proxy[exact]' and check the "
                             "path/format; refusing to start with an estimated window guard. %s"
                             % (name, tokenizer, counter.kind))
        specs.append(ProfileSpec(name, values, dict(raw_cfg), tokenizer, counter))
    alias_owners = {}
    for spec in specs:
        for alias in spec.values.get("engine_aliases", []):
            owner = alias_owners.setdefault(alias, spec.name)
            if owner != spec.name:
                raise ValueError("engine_aliases name %r is shared by profiles %r and %r" % (alias, owner, spec.name))
            for other in specs:
                if other is not spec and other.matches(alias):
                    raise ValueError("profile %r engine_aliases name %r also matches profile %r"
                                     % (spec.name, alias, other.name))
    default = raw_cfg.get("default_profile") or ""
    if default:
        matches = [s for s in specs if s.name == default and not s.pattern]
        if not matches:
            raise ValueError("default_profile %r must name an exact (non-pattern) profile" % default)
    return specs, default


class ProfileAutoSaver:
    """One worker; only the currently active concrete model may save the one active engine slot."""

    def __init__(self, dispatcher: "ProfileProxy"):
        self.dispatcher = dispatcher
        self.stop_ev = threading.Event()
        self.th = None

    def start(self):
        thread = threading.Thread(target=self._loop, daemon=True, name="model-profile-autosave")
        return self.dispatcher.lifecycle.start_worker(self, thread)

    def stop(self):
        self.stop_ev.set()

    def _loop(self):
        while not self.stop_ev.wait(1.0):
            d = self.dispatcher
            while not self.stop_ev.is_set():
                if d.lock.acquire(timeout=0.05):
                    break
            else:
                return
            try:
                if self.stop_ev.is_set():
                    return
                current = d.contexts.get(d.active_model)
                if current is None or current.autosaver is None or not current.cfg.autosave:
                    continue
                if time.time() - ((current.up.state or {}).get("t_end", 0)) < current.cfg.autosave_poll_s:
                    continue
                if self.stop_ev.is_set():
                    return
                try:
                    current.autosaver.tick()
                except Exception as e:  # noqa: BLE001
                    d.journal.log("autosave_error", step="profile_tick", model=d.active_model, error=repr(e)[:300])
            finally:
                d.lock.release()


class ProfileProxy:
    """Model-selecting facade used by the normal HTTP/API handler.

    The legacy Proxy is constructed separately when no profiles are configured;
    this class is never on that path.
    """

    def __init__(self, legacy, args, raw_cfg: dict, specs: list[ProfileSpec], default_profile: str = ""):
        self.base_proxy = legacy
        self.args = args
        self.raw_cfg = raw_cfg
        self.specs = specs
        self.default_profile = default_profile
        self.lock = threading.RLock()
        self.lifecycle = legacy.lifecycle
        self.up = legacy.up
        self.store = legacy.store
        self.journal = legacy.journal
        self.engine = legacy.engine
        self.mode = legacy.mode
        self.contexts: dict[str, Proxy] = {}
        self.context_specs: dict[str, ProfileSpec] = {}
        # Resource ownership is not runtime readiness. Failed/interrupted lazy
        # initializers must remain owned until global quiescence, never routable.
        self._initializing_stores: list[Store] = []
        self.archive_readers: dict[str, Proxy] = {}
        self.active_model: str | None = None
        self.owners = SlotOwners(os.path.join(os.path.abspath(args.data), OWNERS_FILE))
        self.autosaver = None
        self.archiver = None
        # Start lazily after a concrete profile's automatic choices have been applied.
        # In off mode no managed-state worker may run.

    @property
    def cfg(self):
        return self.base_proxy.cfg

    @property
    def tc(self):
        return self.base_proxy.tc

    @managed
    def saved_states(self) -> list:
        with self.lock:
            self.lifecycle.check()
            proxies = [self.base_proxy, *self.contexts.values()]
        out, seen = [], set()
        for proxy in proxies:
            for state in proxy.saved_states():
                if id(state) not in seen:
                    seen.add(id(state))
                    out.append(state)
        return out

    @managed
    def saved_state_view(self) -> dict:
        return {"suspended": [r for s in self.saved_states() for r in s.view()]}

    @managed
    def saved_state_reset(self, model=None) -> dict:
        if model is not None and not isinstance(model, str):
            raise ValueError("model must be a string")
        with self.lock:
            self.lifecycle.check()
            return {"cleared": [k for s in self.saved_states() for k in s.reset(model)]}

    def profile_summary(self) -> list[dict]:
        return [s.summary() for s in self.specs]

    def resolve(self, requested) -> tuple[str, ProfileSpec, bool]:
        name = requested if isinstance(requested, str) else ""
        exact = next((s for s in self.specs if not s.pattern and s.name == name), None)
        if exact is not None:
            return name, exact, False
        pattern = next((s for s in self.specs if name and s.pattern and s.matches(name)), None)
        if pattern is not None:
            return name, pattern, False
        if self.default_profile:
            spec = next(s for s in self.specs if s.name == self.default_profile)
            return spec.name, spec, True
        names = ", ".join(s.name for s in self.specs)
        shown = repr(requested) if requested is not None else "<missing>"
        raise ProfileError(400, "unknown model %s; configured profiles: %s. Use one of those model ids/patterns or "
                                "set default_profile to an exact profile" % (shown, names), "unknown_model")

    def _activate_strata(self, model: str):
        """PolyStrata has one active model. A one-token raw probe selects it before its n_ctx is read.

        A raw one-token probe selects the model before its n_ctx is read and can replace the engine's live prompt.
        Reuse requires the same requested model and either a matching/absent status name without a falsy `loaded`
        (legacy rule, kept for older Strata that omits the field) or an explicitly declared engine_aliases identity
        with boolean `loaded: true`. Never learn aliases from a later, uncorrelated status GET.
        Engines with per-model routing/context selection use their existing selectors instead.
        """
        if self.active_model == model:
            from .engines import _get_json
            status = _get_json(self.up, "/v1/status") or {}
            actual = status.get("model") or status.get("active_model")
            aliases = self.resolve(model)[1].values.get("engine_aliases", [])
            # Legacy reuse (same/absent name) keeps its original tolerance of a missing `loaded` field: older Strata
            # releases do not report it. Only the new declared-alias path requires positive evidence.
            if status.get("loaded", True) and (actual is None or actual == model):
                return
            if status.get("loaded") is True and actual in aliases:
                return
        body = {"model": model, "max_tokens": 1, "temperature": 0, "stream": False,
                "messages": [{"role": "user", "content": "hi"}]}
        st, _, data = self.up.raw("POST", "/v1/chat/completions", json.dumps(body).encode("utf-8"))
        if st >= 400:
            raise ProfileError(502 if st >= 500 else st,
                               "could not activate model %r before reading its context (HTTP %d): %s"
                               % (model, st, data[:300].decode("utf-8", "replace")), "model_activation_failed")
        self.active_model = model
        child = self.contexts.get(model) if hasattr(self, "contexts") else None
        if child is not None:
            tracker = getattr(child.up, "adopt_engine_counter", None)
            if tracker is not None:
                # The probe is a real request the Tracker does not wrap. Adopt the engine counter
                # so the next check cannot read it as a foreign_request and restore a state that
                # the probe itself did not change (#112).
                from .engines import _get_json
                tracker(_get_json(self.up, "/v1/status") or {})

    @staticmethod
    def _copy_cfg(dst: Config, src: Config):
        for field in dataclasses.fields(Config):
            setattr(dst, field.name, getattr(src, field.name))

    def _make_context(self, model: str, spec: ProfileSpec):
        from . import engines, autoconfig
        from .server import Proxy

        raw, explicit = spec.raw_config()
        cfg = Config.from_dict(raw)
        digest = hashlib.sha256(model.encode("utf-8", "surrogatepass")).hexdigest()[:20]
        directory = os.path.join(os.path.abspath(self.args.data), "models", digest)
        origin = autoconfig.origin(directory)  # before mkdir, metadata or Store
        os.makedirs(directory, exist_ok=True)
        counter = spec.new_counter()
        counter.journal = self.journal
        up = Upstream(self.up.base, self.up.api_key, timeout=self.up.timeout)
        up.profile_model, up.slot_owners = model, self.owners
        engine = engines.setup(cfg, up, self.journal, explicit=explicit, counter=counter,
                               data_dir=directory, origin=origin, mark=True,
                               log=lambda m: print(m, file=__import__("sys").stderr, flush=True))
        if (cfg.slot_save or cfg.live_dump) and not cfg.data_dir:
            cfg.data_dir = directory
        if self.mode != "off" and any(getattr(cfg, k, False) for k in engines.SAVE_PRODUCING):
            outcome, detail = engines.ensure_slot_dir(cfg.slot_dir, up.base)
            if outcome in ("created", "failed", "remote"):
                self.journal.log("profile_slot_dir", model=model, slot_dir=cfg.slot_dir,
                                 outcome=outcome, detail=detail)
        problems = engines.window_problems(cfg, engine, explicit) + engines.window_mismatch(cfg, engine, explicit)
        if problems:
            raise ProfileError(400, "model %r profile has an invalid context window: %s"
                               % (model, "; ".join(e for e, _ in problems)), "invalid_profile_window")
        if cfg.kv_archive and self.mode != "off":
            from .kvarchive import zstd
            if zstd is None:
                raise ProfileError(400, "model %r enables kv_archive but Python >= 3.14 is required" % model)
        try:
            with open(os.path.join(directory, "model.json"), "w", encoding="utf-8") as f:
                json.dump({"model": model, "profile": spec.name}, f, ensure_ascii=False, indent=1)
        except OSError:
            pass
        store = Store(os.path.join(directory, "archive.sqlite"))
        self._initializing_stores.append(store)
        child = Proxy(cfg, up, store, self.journal, counter, mode=self.mode)
        child.lifecycle = self.lifecycle
        # Keep Proxy's regular Lock: autosave/archiving use locked(), which RLock
        # only gained in Python 3.14. Dispatcher serializes outside the child lock.
        child.engine = engine
        child.mgr.conversation_namespace = model

        if engine.router_state is not None:
            # All concrete runtimes share one ownership map; independent maps would overwrite each other's file.
            engine.router_state.owners = self.owners
        up.profile_model = model
        up.slot_owners = self.owners
        if cfg.autosave and self.mode != "off":
            child.enable_autosave(start=False)
            if self.autosaver is None:
                self.autosaver = ProfileAutoSaver(self).start()
        if cfg.kv_archive and self.mode != "off":
            from .kvarchive import enable as enable_kv_archive
            enable_kv_archive(child)
        self.journal.log("model_profile_runtime", model=model, profile=spec.name, store=directory,
                         tokenizer=counter.kind, template="pack" if counter.prompt_template else "builtin-qwen",
                         window=cfg.window)
        # Nothing fallible may follow publication. Stop or any initialization
        # failure leaves the Store owned, but never caches a partial runtime.
        self.lifecycle.check()
        self.context_specs[model] = spec
        self.contexts[model] = child
        self._initializing_stores.remove(store)
        return child

    def _refresh_window(self, model: str, child):
        """Read the active model's context before planning, without cumulative threshold rescaling."""
        from . import engines
        engine = child.engine
        if engine.router_state is not None or getattr(engine, "flavor", None):
            return  # Router/GenericWindow select and apply the requested model in Proxy.chat.
        if engine.kind == "openai":
            return  # No engine context is available: setup already applied the configured fallback and slack.
        if engine.kind == "strata":
            self._activate_strata(model)
        spec = self.context_specs[model]
        raw, explicit = spec.raw_config()
        cfg = Config.from_dict(raw)
        digest = hashlib.sha256(model.encode("utf-8", "surrogatepass")).hexdigest()[:20]
        directory = os.path.join(os.path.abspath(self.args.data), "models", digest)
        # Re-evaluate on a clean Config; apply() alone loses automatic choices.
        detected = engines.detect(child.up, cfg.engine, int(cfg.slot_id or 0))
        if detected.kind == "ds4":
            from .engines import _get_json
            models = _get_json(child.up, "/v1/models") or {}
            mine = next((m for m in models.get("data") or []
                         if model in (m.get("id"), m.get("name"))), None)
            if mine:
                detected.model = model
                detected.n_ctx = int(mine.get("context_length") or 0) or detected.n_ctx
        child.up.set_engine(detected, cfg.slot_dir)
        engines.apply(cfg, detected, self.journal, explicit, log=None)
        from . import autoconfig
        origin = autoconfig.origin(directory)
        detected.data_origin, detected.data_origin_why = origin
        machine = autoconfig.Machine.read(detected)
        chosen = autoconfig.decide(cfg, detected, explicit, machine, exact=child.tc.exact,
                                  existing=(origin[0] == autoconfig.ORIGIN_EARLIER))
        if chosen:
            self.journal.log("auto_config", model=model, machine=machine.summary(),
                             data_folder=origin[0], decisions=[d.summary() for d in chosen if d.changed])
        if (cfg.slot_save or cfg.live_dump) and not cfg.data_dir:
            cfg.data_dir = directory
        self._copy_cfg(child.cfg, cfg)
        child.engine = detected
        if cfg.autosave and self.mode != "off" and child.autosaver is None:
            child.enable_autosave(start=False)
            if self.autosaver is None:
                self.autosaver = ProfileAutoSaver(self).start()
        problems = engines.window_problems(cfg, detected, explicit) + engines.window_mismatch(cfg, detected, explicit)
        if problems:
            raise ProfileError(400, "model %r has an invalid active context window: %s"
                               % (model, "; ".join(e for e, _ in problems)), "invalid_profile_window")

    @managed_chat
    def chat(self, req: dict, hint: str | None = None, emit=None, twin: str | None = None):
        try:
            model, spec, used_default = self.resolve(req.get("model"))
        except ProfileError as e:
            return _error(e)
        # The concrete model is forced on the client request and on every
        # internal call by Upstream._model. Unknown ids never reach this path.
        routed = {**req, "model": model}
        with self.lock:
            self.lifecycle.check()
            try:
                child = self.contexts.get(model)
                if child is None:
                    if getattr(self.engine, "kind", None) == "strata":
                        self._activate_strata(model)  # detect the target's n_ctx, not the previously active model's
                    child = self._make_context(model, spec)
                self._refresh_window(model, child)
                self.active_model = model
                if used_default:
                    self.journal.log("model_profile_default", requested=req.get("model"), model=model,
                                     profile=spec.name)
                self.journal.log("model_profile", model=model, profile=spec.name, default=used_default,
                                 window=child.cfg.window)
                return child.chat(routed, hint, emit, twin)
            except ProfileError as e:
                self.journal.log("model_profile_refused", model=model, status=e.status, error=e.message[:300])
                return _error(e)

    @managed_count
    def count_tokens(self, req: dict):
        """Anthropic count_tokens: apply the same fail-closed model validation and tokenizer/template selection."""
        try:
            model, spec, _ = self.resolve(req.get("model"))
            with self.lock:
                self.lifecycle.check()
                child = self.contexts.get(model)
                if child is None:
                    if getattr(self.engine, "kind", None) == "strata":
                        self._activate_strata(model)
                    child = self._make_context(model, spec)
                self._refresh_window(model, child)
                n, _ = child.mgr.estimate(req.get("messages") or [], req.get("tools"))
                return 200, {"input_tokens": int(n)}
        except ProfileError as e:
            status, body, _ = _error(e)
            return status, body

    def _child_for(self, conv: str | None = None, rid: str | None = None):
        # Dashboard/archive reads must survive a restart without loading a model
        # or probing the engine. Lightweight facades reuse only Proxy's archive
        # and mark methods; they never handle chat or saved-state operations.
        from pathlib import Path
        with self.lock:
            self.lifecycle.check()
            root = Path(os.path.abspath(self.args.data)) / "models"
            for metadata in sorted(root.glob("*/model.json")):
                try:
                    model = json.loads(metadata.read_text(encoding="utf-8"))["model"]
                    if model in self.contexts or model in self.archive_readers:
                        continue
                    concrete, spec, defaulted = self.resolve(model)
                    if defaulted or concrete != model:
                        continue
                    digest = hashlib.sha256(model.encode("utf-8", "surrogatepass")).hexdigest()[:20]
                    if metadata.parent.name != digest or not (metadata.parent / "archive.sqlite").is_file():
                        continue
                    reader = copy.copy(self.base_proxy)
                    reader.store = Store(str(metadata.parent / "archive.sqlite"))
                    reader.cfg = Config.from_dict(spec.raw_config()[0])
                    reader.tc = spec.new_counter()
                    self.archive_readers[model] = reader
                except (OSError, ValueError, KeyError, TypeError, ProfileError):
                    continue
            children = list(self.contexts.values()) + [r for m, r in self.archive_readers.items()
                                                        if m not in self.contexts]
            if conv:
                return next((c for c in children if c.store.has_conv(conv)), None)
            if rid:
                return next((c for c in children if c.store.get(rid)), None)
            return None

    @managed
    def store_for(self, conv: str | None = None, rid: str | None = None):
        child = self._child_for(conv, rid)
        return child.store if child is not None else self.store

    @managed
    def marks(self, conv: str):
        child = self._child_for(conv=conv)
        return child.marks(conv) if child is not None else self.base_proxy.marks(conv)

    @managed
    def mark_action(self, data: dict):
        child = self._child_for(conv=data.get("conv"))
        return (child or self.base_proxy).mark_action(data)

    def twin_precheck(self, req: dict, hint=None, twin=None) -> None:
        """Twin boundary validation on the profile that will serve the request (see Manager.twin_precheck).

        A ProfileProxy routes by model and ``twin_protocol`` can be set per profile, so the check is made by
        the child that already exists for that model. It never loads a model to answer a refusal: on the
        very first request of a profile the base proxy answers, and the refusal of :meth:`chat` still maps
        to 400 on the non-streaming path.
        """
        try:
            model, _spec, _used = self.resolve(req.get("model"))
        except ProfileError:
            return                     # an unknown model is the router's own 4xx, not a twin refusal
        child = self.contexts.get(model) or self.base_proxy
        if child is not None:
            child.twin_precheck({**req, "model": model}, hint, twin)

    def workers(self):
        """Registered running workers; immutable after lifecycle stop."""
        return list(self.lifecycle.workers())

    def close(self):
        """Same fast-stop/quiescence contract as Proxy.close, shared by every child."""
        return self.lifecycle.close(lambda: [self.store] +
                                    list(self._initializing_stores) +
                                    [c.store for c in self.contexts.values()] +
                                    [c.store for c in self.archive_readers.values()])
