"""Render a pack's own Qwen-family chat template for the final window check.

The tokenizer vocabulary does not specify the prompt: fine-tunes such as Tiel
ship a different template, including additional instructions and tool framing.
Planning still uses attributed Qwen pieces; the last guard counts the full
pack-rendered prompt before any chat request is sent.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from .render import (VISION, UnsupportedPicture, _args, _has_image, _text_of, literal_marker_count, parts_of,
                     picture_contract)


# Mistral templates write one [IMG] per picture; the engine expands it to the whole block (rows, [IMG_BREAK], [IMG_END]).
MISTRAL_IMAGE = '[IMG]'
MISTRAL_QUOTE = '[IMG ]'       # the same spelling as ordinary text, which is how the engine tokenizes a quoted one


def _picture_marker(source):
    """The spelling this template writes for a picture. Qwen's stays the default for every other template."""
    return MISTRAL_IMAGE if MISTRAL_IMAGE in source and '<|image_pad|>' not in source else VISION


def _quote_mistral(value):
    """Copy of decoded template input whose literal [IMG] spellings cannot be taken for the template's own markers."""
    if isinstance(value, str):
        return value.replace(MISTRAL_IMAGE, MISTRAL_QUOTE)
    if isinstance(value, dict):
        # only a picture item's source is bytes: a tool argument that happens to be called "source" is prompt text
        image = value.get('type') == 'image'
        return {_quote_mistral(k): (v if image and k == 'source' else _quote_mistral(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_quote_mistral(v) for v in value]
    return value


class _ToolView(dict):
    """Una definizione di strumento nella forma *scartata* (il contenuto di `function`, convenzione Qwen/Strata)
    che risponde anche a `tool.function` restituendo la definizione stessa, per i template scritti sulla forma
    avvolta di OpenAI (entrambi i template di Spark fanno `tool.function | tojson`).
    `function` NON è una chiave: `keys()`, `items()` e il `tojson` dell'intero oggetto vedono esattamente la
    definizione di prima, byte per byte, quindi il prompt dei template già supportati non cambia di un carattere
    (duplicare la proprietà lo cambierebbe: un template che serializza l'intero strumento scriverebbe anche la
    copia annidata). Issue #95.
    """
    __slots__ = ()

    def __getitem__(self, key):
        if key == 'function' and not dict.__contains__(self, 'function'):
            return dict(self)     # dict semplice: stesso contenuto, nessuna ricorsione su tool.function.function
        return dict.__getitem__(self, key)


def _tool_view(tdef):
    return _ToolView(tdef) if isinstance(tdef, dict) else tdef


def _openai_tools(tools):
    """Canonical input used by common_chat_tools_to_json_oaicompat, not client extras."""
    out = []
    for tool in tools or []:
        fn = tool.get('function') if isinstance(tool, dict) else None
        if not isinstance(fn, dict) or tool.get('type') != 'function' or 'name' not in fn:
            raise ValueError('openai pack tools require type=function and function.name')
        out.append({'type': 'function', 'function': {
            'name': fn['name'], 'description': fn.get('description', ''),
            'parameters': fn.get('parameters', {})}})
    return out or None


class PackTemplate:
    def __init__(self, path, *, tools_format='strata'):
        if tools_format not in ('strata', 'openai'):
            raise ValueError("template_tools_format must be 'strata' or 'openai'")
        self.tools_format = tools_format
        try:
            from jinja2.sandbox import ImmutableSandboxedEnvironment
            env = ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True,
                                                 extensions=['jinja2.ext.loopcontrols'])
            env.filters['tojson'] = lambda value, **kw: json.dumps(value, **{'ensure_ascii': False, **kw})
            env.filters['from_json'] = json.loads

            def fail(message):
                raise ValueError(str(message))

            env.globals['raise_exception'] = fail
            self.path = str(path)
            source = Path(path).read_text(encoding='utf-8')
            source = re.sub(r'({%-?\s*)endgeneration(\s*-?%})', r'\1endif\2', source)
            source = re.sub(r'({%-?\s*)generation(\s*-?%})', r'\1if true\2', source)
            self.marker = _picture_marker(source)
            self.template = env.from_string(source)
        except Exception as error:
            # Loading a discovered template must not silently restore the old counter.
            raise ValueError('cannot load pack chat template %s: %s; install mnemonic-proxy[exact]'
                             % (path, error)) from error

    def render(self, messages, tools, kwargs, with_counts=False):
        """The prompt the engine will tokenize, as rendered by the pack's own template.

        Pictures pass through as parts (render.parts_of), the items openai_to_messages hands the template: it writes
        one vision marker per picture and never the bytes. One marker costs the engine a dynamic number of tokens
        (its vision tower expands the pad, capped by the engine's own limit) and no engine endpoint reports that
        number beforehand, so the caller budgets markers with cfg.image_tokens: pass with_counts=True and count them
        through Manager.piece_tokens, which already applies that allowance.

        The allowance is honest only while the markers *are* the pictures the engine will read, so the contract is
        checked from both ends and a mismatch is a refusal, never an approximation: render.picture_contract rejects
        what the adapter would not read at all (a leading system message's picture - the pack template raises on
        those; a part with no readable source; a picture under a type the engine drops), and the markers the template
        wrote have to come out of that same number.

        A Mistral template writes [IMG] instead of the Qwen marker. Its markers are returned as VISION, the one
        spelling the planner and the guard price, after literal [IMG] text in the request has been set apart: that
        spelling is short enough to be quoted in ordinary conversations, and a quote is not a picture.
        """
        expected = picture_contract(messages)
        normalized = []
        for i, msg in enumerate(messages):
            role = msg.get('role')
            if role == 'developer':
                role = 'system'
            if role == 'system' and i > 0 and self.tools_format == 'strata':
                role = 'user'
            content = msg.get('content')
            if _has_image(content):
                # vetted by picture_contract: a leading system message got there, no source is empty
                body = parts_of(content, 'messages[%d].content' % i)
            elif self.tools_format == 'openai' and isinstance(content, list):
                # common's string-content normalization joins text parts with newlines.
                body = ''
                for part in content:
                    if isinstance(part, dict) and part.get('type') == 'text':
                        body += ('\n' if body else '') + part.get('text', '')
            else:
                # a picture-free content goes to the template as its text, exactly as _parts_of flattens it
                body = _text_of(content)
            out = {'role': role, 'content': body}
            if msg.get('reasoning_content'):
                out['reasoning_content'] = msg['reasoning_content']
            if msg.get('tool_call_id'):
                out['tool_call_id'] = msg['tool_call_id']
            if msg.get('tool_calls'):
                out['tool_calls'] = []
                for call in msg['tool_calls']:
                    fn = call.get('function', call)
                    out['tool_calls'].append({'function': {'name': fn.get('name'),
                                                           'arguments': _args(fn.get('arguments'))},
                                              **({'id': call['id']} if call.get('id') else {})})
            # PolyStrata ignores completed empty assistant turns. A message with parts is never treated as empty:
            # a picture is content, and dropping the turn would silently drop the engine's promise of seeing it.
            if (self.tools_format == 'strata' and i != len(messages) - 1 and role == 'assistant' and isinstance(out['content'], str)
                    and not out['content'].strip() and not out.get('tool_calls')):
                continue
            normalized.append(out)
        if self.marker != VISION:
            normalized, tools = _quote_mistral(normalized), _quote_mistral(tools)
        # Frontend contract, not a model-family heuristic. Preserve the default.
        tdefs = _openai_tools(tools) if self.tools_format == 'openai' else [
            _tool_view(t.get('function', t) if t.get('type') == 'function' else t)
            for t in tools or []] or None
        try:
            rendered = self.template.render(messages=normalized, tools=tdefs, add_generation_prompt=True,
                                            **{'enable_thinking': True, **kwargs})
        except Exception as error:
            raise ValueError('pack chat template could not render request: %s' % error) from error
        if self.marker != VISION:
            rendered = rendered.replace(self.marker, VISION)
        # Markers counted on the rendered text: what the template actually wrote is what the guard budgets, and it
        # has to be the pictures the request carries. Fewer markers means a picture the engine will not read (the
        # guard would have priced a token that is not in the prompt), more means a picture nobody priced: either way
        # the counted prompt is not the prompt the engine will build, so this fails closed - a missing marker is
        # never tolerated and never re-estimated.
        markers = rendered.count(VISION)
        # A marker can be *quoted text* too - someone pasting the spelling into a message is not attaching a
        # picture, and the template prints the quote verbatim. It must neither break the equality below (which
        # compares the pictures being sent) nor be priced as a picture: the guard subtracts it from the budget.
        quoted = literal_marker_count(messages, tools)
        if markers - quoted != expected:
            raise UnsupportedPicture(
                'pack chat template wrote %d vision marker(s) for the %d picture(s) the request carries%s: cannot '
                'budget a prompt whose pictures the template did not write'
                % (markers - quoted, expected,
                   "" if not quoted else " (besides %d marker(s) quoted as text)" % quoted))
        return (rendered, markers) if with_counts else rendered


def discover(tokenizer_path, *, tools_format='strata'):
    path = Path(tokenizer_path)
    directory = path if path.is_dir() else path.parent
    template = directory / 'chat_template.jinja'
    return PackTemplate(template, tools_format=tools_format) if template.is_file() else None
