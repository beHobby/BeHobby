"""Find (and mark) screen text in Django templates that is not yet marked for translation.

Used two ways:
- `python manage.py mark_translations` wraps plain texts in {% translate %} and texts with
  variables in {% blocktranslate %} (with a plural form for `|pluralize`).
- A test fails when a template gains text that is not marked, so every new screen is translatable.

The scanner knows enough HTML and template syntax to leave alone: tags and their attributes (except
title, placeholder, alt and aria-label), <script>, <style>, comments, and text already inside
{% blocktranslate %}.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

TEMPLATE_TOKEN = re.compile(r"({%.*?%}|{{.*?}}|{#.*?#})", re.S)
SKIP_ELEMENTS = ("script", "style", "textarea", "pre", "code")
SKIP_BLOCKS = {"comment": "endcomment", "verbatim": "endverbatim", "blocktranslate": "endblocktranslate",
               "blocktrans": "endblocktrans"}
TRANSLATED_ATTRS = ("title", "placeholder", "alt", "aria-label")
ATTR = re.compile(r'(?<![\w-])(' + "|".join(TRANSLATED_ATTRS) + r')="([^"{}<>]*)"')
# Words that are the same in every language: brands, units, codes.
SAME_EVERYWHERE = {
    "BeSync", "BeHobby", "BrickLink", "BrickOwl", "Brick Owl", "WooCommerce", "Bricqer", "BrickStore", "Brickset",
    "Rebrickable", "Brickognize", "HetrixTools", "DeepL", "PayPal", "Stripe", "Excel", "CSV", "XML", "BSX", "QR",
    "EUR", "VAT", "BL", "BO", "OK", "SKU", "ID", "Mr", "Mrs", "px", "PDF",
}
LEAD = re.compile(r"^[^\w\"'(€$£]*", re.U)
TRAIL_CHARS = set(" \t\r\n→←↑↓↗↘›‹»«·–—|✓✔✗✕×+＋⚠🛠")


@dataclass
class Run:
    """Consecutive screen text and {{ variables }}, with no tag in between."""
    start: int
    end: int
    parts: list = field(default_factory=list)  # ("t", text) or ("v", "{{ expr }}")

    @property
    def text(self) -> str:
        return "".join(p for k, p in self.parts if k == "t")


def _letters(s: str) -> int:
    return sum(ch.isalpha() for ch in s)


def needs_translation(run: Run) -> bool:
    words = html.unescape(run.text)
    if _letters(words) < 2:
        return False
    core = re.sub(r"^\W+|\W+$", "", words)
    if core in SAME_EVERYWHERE:
        return False
    if re.fullmatch(r"[A-Z0-9_./#%-]{1,4}", core):  # codes such as N, U, A1, CSV
        return False
    if re.fullmatch(r"[\w-]+\.[a-z]{2,4}", core):  # file names such as lots.csv
        return False
    return True


def scan(source: str):
    """Yield (kind, start, end, payload): runs of screen text, and translatable attributes."""
    pieces = TEMPLATE_TOKEN.split(source)
    pos = 0
    in_tag = False
    quote = ""
    tag_name = ""
    skip_element = ""
    skip_block = ""
    run: Run | None = None

    def close_run():
        nonlocal run
        if run is not None and run.parts:
            yield_run = run
            run = None
            return yield_run
        run = None
        return None

    out = []
    for i, piece in enumerate(pieces):
        is_token = i % 2 == 1
        start = pos
        pos += len(piece)
        if is_token:
            if piece.startswith("{%"):
                name = piece[2:-2].strip().split(" ")[0] if piece[2:-2].strip() else ""
                if skip_block:
                    if name == skip_block:
                        skip_block = ""
                    continue
                if name in SKIP_BLOCKS:
                    skip_block = SKIP_BLOCKS[name]
                if not in_tag:
                    r = close_run()
                    if r:
                        out.append(("run", r.start, r.end, r))
                continue
            if piece.startswith("{#") or in_tag or skip_block or skip_element:
                continue
            # a variable inside screen text
            if run is None:
                run = Run(start, start)
            run.parts.append(("v", piece))
            run.end = pos
            continue
        if skip_block:
            continue
        # plain text: walk through HTML
        j = 0
        n = len(piece)
        while j < n:
            if in_tag:
                ch = piece[j]
                if quote:
                    if ch == quote:
                        quote = ""
                elif ch in "\"'":
                    quote = ch
                elif ch == ">":
                    in_tag = False
                    if not skip_element and tag_name in SKIP_ELEMENTS:
                        skip_element = tag_name
                    elif skip_element and tag_name == "/" + skip_element:
                        skip_element = ""
                j += 1
                continue
            lt = piece.find("<", j)
            while lt != -1 and not (lt + 1 < n and (piece[lt + 1].isalpha() or piece[lt + 1] in "/!")):
                lt = piece.find("<", lt + 1)
            text_end = n if lt == -1 else lt
            if text_end > j and not skip_element:
                if run is None:
                    run = Run(start + j, start + j)
                run.parts.append(("t", piece[j:text_end]))
                run.end = start + text_end
            if lt == -1:
                break
            # a tag starts: the run ends here
            r = close_run()
            if r:
                out.append(("run", r.start, r.end, r))
            if piece.startswith("<!--", lt):
                close = piece.find("-->", lt)
                j = n if close == -1 else close + 3
                continue
            m = re.match(r"<(/?[a-zA-Z][\w-]*)", piece[lt:])
            tag_name = m.group(1).lower() if m else ""
            in_tag = True
            quote = ""
            j = lt + 1
            if not skip_element:
                for am in ATTR.finditer(piece, lt):
                    gt = piece.find(">", lt)
                    if gt != -1 and am.start() > gt:
                        break
                    if _letters(html.unescape(am.group(2))) >= 2 and am.group(2).strip() not in SAME_EVERYWHERE:
                        out.append(("attr", start + am.start(2), start + am.end(2), am.group(2)))
    r = close_run()
    if r:
        out.append(("run", r.start, r.end, r))
    return out


def unmarked(source: str) -> list[str]:
    """Screen texts and attributes that still need marking (empty = all done)."""
    found = []
    for kind, _s, _e, payload in scan(source):
        if kind == "attr":
            found.append(payload)
        elif needs_translation(payload):
            found.append(" ".join(payload.text.split()))
    return found


# --- marking -----------------------------------------------------------------------------------

def _quote(text: str) -> str | None:
    if "\\" in text:
        return None
    if '"' not in text:
        return f'"{text}"'
    if "'" not in text:
        return f"'{text}'"
    return None


def _var_name(expr: str, used: dict) -> str:
    if expr in used:
        return used[expr]
    base = expr.split("|")[0].strip().split(".")[-1]
    base = re.sub(r"\W", "_", base).strip("_") or "value"
    if base[0].isdigit() or base in ("count", "counter", "with", "as"):
        base = "value"
    name = base
    k = 2
    while name in used.values():
        name = f"{base}{k}"
        k += 1
    used[expr] = name
    return name


def _mark_run(run: Run) -> str | None:
    raw_first = run.parts[0][1] if run.parts[0][0] == "t" else ""
    raw_last = run.parts[-1][1] if run.parts[-1][0] == "t" else ""
    lead_ws = raw_first[:len(raw_first) - len(raw_first.lstrip())]
    trail_ws = raw_last[len(raw_last.rstrip()):]
    # whitespace inside the text is collapsed (it renders the same in HTML); entities become characters
    # (entities such as &amp; stay as they are: template literals are not escaped again)
    parts = [[k, re.sub(r"\s+", " ", v) if k == "t" else v] for k, v in run.parts]
    lead = trail = ""
    if parts[0][0] == "t":
        m = LEAD.match(parts[0][1])
        lead = m.group(0)
        parts[0][1] = parts[0][1][len(lead):]
    if parts[-1][0] == "t":
        text = parts[-1][1]
        k = len(text)
        while k > 0 and text[k - 1] in TRAIL_CHARS:
            k -= 1
        trail = text[k:]
        parts[-1][1] = text[:k]
    lead = lead_ws + lead.lstrip()
    trail = trail.rstrip() + trail_ws

    vars_ = [p for p in parts if p[0] == "v"]
    if not vars_:
        text = parts[0][1].strip()
        if _letters(text) < 2:
            return None
        q = _quote(text)
        if q is None or "{" in text or "}" in text:
            return f"{lead}{{% blocktranslate %}}{text}{{% endblocktranslate %}}{trail}" if "{" not in text else None
        return f"{lead}{{% translate {q} %}}{trail}"

    used: dict = {}
    plural_exprs = [p[1][2:-2].strip() for p in vars_ if re.search(r"\|\s*pluralize", p[1])]
    counter_base = None
    bases = {re.sub(r"\s*\|\s*pluralize.*$", "", e) for e in plural_exprs}
    if len(bases) == 1:
        counter_base = bases.pop()
    singular, plural, withs = [], [], []
    for kind, val in parts:
        if kind == "t":
            if "{" in val or "}" in val:
                return None
            singular.append(val)
            plural.append(val)
            continue
        expr = val[2:-2].strip()
        if counter_base and re.fullmatch(re.escape(counter_base) + r"\s*\|\s*pluralize(:\s*['\"][^'\"]*['\"])?", expr):
            arg = re.search(r"pluralize:\s*['\"]([^'\"]*)['\"]", expr)
            one, many = ("", "s")
            if arg:
                bits = arg.group(1).split(",")
                one, many = (bits[0], bits[1]) if len(bits) == 2 else ("", bits[0])
            singular.append(one)
            plural.append(many)
            continue
        if counter_base and expr == counter_base:
            singular.append("{{ counter }}")
            plural.append("{{ counter }}")
            continue
        name = _var_name(expr, used)
        if name not in [w.split("=")[0] for w in withs]:
            withs.append(f"{name}={expr}")
        singular.append(f"{{{{ {name} }}}}")
        plural.append(f"{{{{ {name} }}}}")
    s_text = "".join(singular).strip()
    p_text = "".join(plural).strip()
    if _letters(re.sub(r"{{.*?}}", "", s_text)) < 2:
        return None
    opts = ""
    if counter_base:
        opts += f" count counter={counter_base}|count_of"
    if withs:
        opts += " with " + " ".join(withs)
    if counter_base:
        body = f"{s_text}{{% plural %}}{p_text}"
    else:
        body = s_text
    return f"{lead}{{% blocktranslate{opts} %}}{body}{{% endblocktranslate %}}{trail}"


def mark(source: str) -> tuple[str, int, list[str]]:
    """Return (new source, number of texts marked, texts left alone because they need a person)."""
    edits = []
    left = []
    for kind, s, e, payload in scan(source):
        if kind == "attr":
            text = " ".join(payload.split())
            q = _quote(text)
            if q is None:
                left.append(payload)
                continue
            edits.append((s, e, f"{{% translate {q} %}}"))
        elif needs_translation(payload):
            new = _mark_run(payload)
            if new is None:
                left.append(" ".join(payload.text.split()))
                continue
            edits.append((s, e, new))
    if not edits:
        return source, 0, left
    out = source
    for s, e, new in sorted(edits, reverse=True):
        out = out[:s] + new + out[e:]
    if not re.search(r"{%\s*load\s[^%]*\bi18n\b", out):
        m = re.match(r"\s*{%\s*extends [^%]*%}", out)
        out = (out[:m.end()] + "{% load i18n %}" + out[m.end():]) if m else "{% load i18n %}" + out
    return out, len(edits), left
