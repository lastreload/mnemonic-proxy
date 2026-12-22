"""Conservative, opt-in extraction of literal user rules (no model or external I/O)."""
import re

_HEADER = re.compile(r'\b(conventions?|rules|decisions|convenzioni|regole|decisioni)\b', re.I)
_NUMBER = re.compile(r'^\s*\d+[.)]\s+\S')
_IMPERATIVE = re.compile(r'^(always\b|must\b|do not\b|never\b|sempre\b|non devi\b)', re.I)


def candidates(text, first=False):
    """At most 16 lines, unchanged; ignore fenced code and quoted examples.

    Numbered rules require a rule/convention header in the first substantive user message.
    Other messages contribute only standalone imperative lines, not keyword mentions in prose.
    This is a heuristic, not a semantic classifier; false positives are possible.
    """
    lines = (text or '')[:32768].splitlines()[:256]
    numbered = first and bool(_HEADER.search('\n'.join(lines[:2])))
    fence, out = False, []
    for line in lines:
        s = line.strip()
        if s.startswith(('```', '~~~')):
            fence = not fence
            continue
        if fence or not 15 <= len(line) <= 512 or s.startswith(('>', '#', '"', "'")):
            continue
        if re.search(r'\b(yet|for now|this turn|per ora|questo turno)\b', s, re.I):
            continue  # temporary turn-local restrictions are not durable conventions
        if (numbered and _NUMBER.match(line)) or _IMPERATIVE.match(s):
            if line not in out:
                out.append(line)
            if len(out) >= 16:
                break
    return out
