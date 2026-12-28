"""B587: which claims from a work chat are worth recalling in a later one.

Most of what a person types to an agent is about this chat only: requests, approvals, questions, passing status. Those
claims are stored like any other (tag, do not drop) and marked:

  lasting   still useful in a different chat weeks later: a preference, a standing rule, a decision, how the project
            works, what the user has or lacks
  one_off   about this chat only; not recalled
  unsure    neither is clear

The model proposes one of the three and `decide` can only lower it (PRINCIPLES 3). A sentence that is a bare
instruction or a question does not state a lasting fact unless it carries a standing cue ("always", "from now on",
"after every test"). `own_words` removes what the user pasted or quoted first: those are someone else's words.
"""

from __future__ import annotations

import re
from typing import Any

_I = re.IGNORECASE
PASTE_MARK = "[pasted text]"

_BLOCKS = (
    re.compile(r"<pasted_content\b[^>]*>.*?(?:</pasted_content[^>]*>|\Z)", _I | re.DOTALL),
    re.compile(r"```.*?(?:```|\Z)", re.DOTALL),
    re.compile(r"^Traceback \(most recent call last\):.*?(?:\n\s*\n|\Z)", re.MULTILINE | re.DOTALL),
)
_PASTED_LINE_RE = re.compile(
    r"^\s*(?:>"                                                      # a quoted line
    r"|\|.*\|\s*$"                                                   # a table row
    r"|\[?\d{4}-\d\d-\d\d[T ]\d\d:\d\d"                              # a log line
    r"|(?:\([\w.-]+\)\s*)?[\w.-]+@[\w.-]+[^\n]*[$%#]\s"              # a shell prompt
    r"|[$❯]\s+\S)")
_QUOTED_SPAN_RE = re.compile(r"\"[^\"\n]*\"|“[^”\n]*”")
_RULE_LINE_RE = re.compile(r"^\s*(?:#{2,}|-{3,}|={3,}|\*{3,}|_{3,})\s*$", re.MULTILINE)
_MIN_QUOTED_WORDS = 5
_MIN_BLOCK_WORDS = 40


def own_words(text: str) -> str:
    """The turn without what the user pasted or quoted. Every kept run of text is verbatim, so a quote taken from the
    result is still a span of the original turn."""
    out = text or ""
    for block in _BLOCKS:
        out = block.sub(f"\n{PASTE_MARK}\n", out)
    # a bare rule line sets off a longer block of material brought in from elsewhere
    for m in _RULE_LINE_RE.finditer(out):
        if len(out[m.end():].split()) >= _MIN_BLOCK_WORDS and out[:m.start()].strip():
            out = f"{out[:m.start()]}\n{PASTE_MARK}\n"
            break
    out = "\n".join(PASTE_MARK if _PASTED_LINE_RE.match(line) else line for line in out.split("\n"))
    out = _QUOTED_SPAN_RE.sub(
        lambda m: PASTE_MARK if len(m.group(0).split()) >= _MIN_QUOTED_WORDS else m.group(0), out)
    return re.sub(rf"(?:{re.escape(PASTE_MARK)}\s*)+", f"{PASTE_MARK}\n", out).strip()


def own_word_count(text: str) -> int:
    return len(re.findall(r"\w+", text.replace(PASTE_MARK, " ")))


_STANDING_RE = re.compile(
    r"\b(?:always|never|from now on|going forward|in (?:the )?future|by default|as a rule|(?:a|the|my|our) rule"
    r"|every time|each time|whenever|(?:after|before|for|on|with) (?:every|each|any|all)|anymore|any more)\b", _I)
_REQUEST_RE = re.compile(r"^(?:can|could|would|will)\s+(?:you|we|u)\b|^let'?s\b|^i\s+(?:want|need|would like)\s+you\s+to\b",
                         _I)
_LEAD_RE = re.compile(r"^(?:(?:ok(?:ay)?|yes|yeah|yep|no|sure|great|good|thanks?|please|pls|then|and|now|also|so|but|first"
                      r"|next|just|go ahead(?: and)?)\b[\s,.:;!-]*)+", _I)


def standing_cue(sentence: str) -> bool:
    return bool(_STANDING_RE.search(sentence or ""))


def _sentence(text: str, quote: str) -> str:
    """The sentence(s) of `text` the quote sits in."""
    at = text.find(quote)
    if at < 0:
        return quote
    ends = [m.end() for m in re.finditer(r"[.?!]+(?=\s|$)|\n+", text)]
    start = max([e for e in ends if e <= at], default=0)
    stop = min([e for e in ends if e >= at + len(quote)], default=len(text))
    return text[start:stop].strip()


def stated_as_standing(text: str, quote: str) -> bool:
    return standing_cue(_sentence(text, quote))


def is_instruction(sentence: str, nlp: Any) -> bool:
    """A request to do something now: "can you ...", "let's ...", or an imperative (a base verb with no subject)."""
    s = _LEAD_RE.sub("", (sentence or "").strip()).strip()
    if not s:
        return True                       # nothing but "ok, go ahead"
    if _REQUEST_RE.search(s):
        return True
    if nlp is None:
        return False
    root = next((t for t in nlp(s) if t.dep_ == "ROOT"), None)
    return (root is not None and root.tag_ == "VB"
            and not any(c.dep_ in ("nsubj", "nsubjpass", "aux", "expl") for c in root.children))


def decide(proposed: Any, *, text: str, quote: str, polarity: str = "asserted", nlp: Any = None) -> str:
    """The durability to store. The model's word is kept or lowered, never raised."""
    p = str(proposed or "").strip().lower().replace("-", "_").replace(" ", "_")
    if p != "lasting":
        return "one_off" if p == "one_off" else "unsure"
    sentence = _sentence(text, quote)
    if standing_cue(sentence):
        return "lasting"
    if polarity == "hypothetical" or sentence.rstrip().endswith("?"):
        return "unsure"
    # both the sentence and the part quoted from it: "write it up, and it also needs X" states X
    return "one_off" if is_instruction(sentence, nlp) and is_instruction(quote, nlp) else "lasting"
