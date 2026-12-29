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
from difflib import SequenceMatcher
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
    r"|\|.*\|\s*\Z"                                                  # a table row
    r"|[^\t\n]*\S\t+\S[^\t\n]*\t+\S"                                  # a row of tab-separated cells
    r"|\[?\d{4}-\d\d-\d\d[T ]\d\d:\d\d"                              # a log line
    r"|(?:\([\w.-]+\)\s*)?[\w.-]+@[\w.-]+[^\n]*[$%#]\s"              # a shell prompt
    r"|[$❯]\s+\S)")
_RULE_LINE_RE = re.compile(r"^\s*(?:#{2,}|-{3,}|={3,}|\*{3,}|_{3,})\s*$", re.MULTILINE)
_MIN_QUOTED_WORDS = 5
_MIN_BLOCK_WORDS = 40


def _mask_quoted(line: str) -> str:
    """Replace quoted spans of _MIN_QUOTED_WORDS words or more. A quote mark opens when a word follows it and none
    comes before it, so a quotation inside a quotation stays part of the outer one."""
    spans: list[tuple[int, int]] = []
    opened: list[int] = []
    for i, ch in enumerate(line):
        if ch not in "\"“”":
            continue
        before, after = line[i - 1:i], line[i + 1:i + 2]
        opens = ch == "“" or (ch == '"' and (not before or not (before.isalnum() or before in ".,;:!?)…'"))
                              and bool(after.strip()))
        if opens:
            opened.append(i)
        elif opened:
            start = opened.pop()
            if not opened and len(line[start:i + 1].split()) >= _MIN_QUOTED_WORDS:
                spans.append((start, i + 1))
    for start, stop in reversed(spans):
        line = line[:start] + PASTE_MARK + line[stop:]
    return line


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
    out = "\n".join(_mask_quoted(line) for line in out.split("\n"))
    return re.sub(rf"(?:{re.escape(PASTE_MARK)}\s*)+", f"{PASTE_MARK}\n", out).strip()


def own_word_count(text: str) -> int:
    return len(re.findall(r"\w+", text.replace(PASTE_MARK, " ")))


_STANDING_RE = re.compile(
    r"\b(?:always|never|from now on|going forward|in (?:the )?future|by default|as a rule|(?:a|the|my|our|new) rule|rule \d+"
    r"|every time|each time|whenever|(?:after|before|for|on|with) (?:every|each|any|all)(?!\s+(?:of\s+)?(?:these|those|them|this|the)\b)|anymore|any more)\b", _I)
_REQUEST_RE = re.compile(r"^(?:can|could|would|will)\s+(?:you|we|u)\b|^let'?s\b|^i\s+(?:want|need|would like)\s+you\s+to\b",
                         _I)
_ASKS_RE = re.compile(r"^(?:why|how|what|where|when|who|which)(?:'s\b|\s+(?:is|are|was|were|do|does|did|has|have|had"
                      r"|can|could|should|would|will|about|come)\b)", _I)
_TOLD_RE = re.compile(r"^(?:you\b|i\s+(?:told|asked|said to)\s+(?:you|u)\b)", _I)
_LEAD_RE = re.compile(r"^(?:(?:ok(?:ay)?|yes|yeah|yep|no|sure|great|good|thanks?|please|pls|then|and|now|also|so|but|first"
                      r"|next|just|go ahead(?: and)?)\b[\s,.:;!-]*)+", _I)


def standing_cue(sentence: str) -> bool:
    return bool(_STANDING_RE.search(sentence or ""))


def sentence_of(text: str, quote: str) -> str:
    """The sentence(s) of `text` the quote sits in."""
    at = text.find(quote)
    if at < 0:
        return quote
    ends = [m.end() for m in re.finditer(r"[.?!]+(?=\s|$)|\n+", text)]
    start = max([e for e in ends if e <= at], default=0)
    stop = min([e for e in ends if e >= at + len(quote)], default=len(text))
    return text[start:stop].strip()


def stated_as_standing(text: str, quote: str) -> bool:
    return standing_cue(sentence_of(text, quote))


def is_instruction(sentence: str, nlp: Any) -> bool:
    """A request to do something now: "can you ...", "let's ...", or an imperative (a base verb with no subject)."""
    s = _LEAD_RE.sub("", (sentence or "").strip().lstrip("([{-*• ")).strip()
    if not s:
        return True                       # nothing but "ok, go ahead"
    if _REQUEST_RE.search(s) or _TOLD_RE.search(s):
        return True                       # said to the assistant about what it does here
    if nlp is None:
        return False
    doc = nlp(s)
    if any(t.dep_ in ("nsubj", "nsubjpass", "expl") and doc[0] in t.subtree for t in doc):
        return False                      # it opens with a subject, so it says something about it
    # a parser often takes a bare "use X" for a noun phrase; after "to" the first word is a verb only if it can be one
    probe = nlp("I want to " + s[:1].lower() + s[1:])
    return len(probe) > 3 and probe[3].tag_ == "VB" and _can_be_ordered(probe[3].lower_)


# "need a cache", "have two servers": the subject was left out, nobody was told to do anything
_STATES = frozenset("be need have want like love hate prefer own lack know think believe seem mean".split())


def _can_be_ordered(word: str) -> bool:
    from campy.brain.temporal_lobe.lexicon import wordnet as wn_mod

    wn = wn_mod._wn()
    return word not in _STATES and (wn is None or bool(wn.synsets(word, pos="v")))


_WORD_RE = re.compile(r"[a-z0-9]+")
_EMPTY = frozenset("a an the and or of to in on at for with by from as is are was were be been it its this that these "
                   "those i me my we us our you your they them their he she his her not no do does did has have had will "
                   "would should must can could may might user project so then than there here".split())


def supported(claim: str, quote: str) -> bool:
    """At least half of the claim's content words are in its own quote, spelling and inflection aside: the quote is
    what the claim is checked against later, so it has to be the part that says it."""
    if ":" in (claim or "") and supported(claim.split(":", 1)[1], quote):
        return True                       # in "name: value" the name may be the reader's own label
    said = _WORD_RE.findall((quote or "").lower())
    words = [w for w in _WORD_RE.findall((claim or "").lower()) if w not in _EMPTY]
    hits = sum(any(w == s or w[:4] == s[:4] and len(w) > 3 or SequenceMatcher(None, w, s).ratio() >= 0.8 for s in said)
               for w in words)
    return bool(words) and 2 * hits >= len(words)


def _is_asked(sentence: str, quote: str) -> bool:
    """Is the quoted part what a question asks? People who type without full stops run a statement into a question
    ("our goal is X so is this test helping?"): the part before the question is still stated."""
    s = sentence.rstrip()
    if not s.endswith("?"):
        return False
    before, _, after = s.partition(quote.strip())
    return not re.search(r"\w", after) or bool(_ASKS_RE.search(_LEAD_RE.sub("", before.strip()))) \
        or bool(re.match(r"(?:is|are|was|were|do|does|did|has|have|can|could|should|would|will)\b",
                         _LEAD_RE.sub("", s), _I))


def decide(proposed: Any, *, text: str, quote: str, polarity: str = "asserted", nlp: Any = None) -> str:
    """The durability to store. The model's word is kept or lowered, never raised."""
    p = str(proposed or "").strip().lower().replace("-", "_").replace(" ", "_")
    if p != "lasting":
        return "one_off" if p == "one_off" else "unsure"
    sentence = sentence_of(text, quote)
    if _ASKS_RE.search(_LEAD_RE.sub("", quote.strip())):
        return "unsure"                   # what a question takes for granted is not something the user stated
    if standing_cue(sentence):
        return "lasting"
    if polarity == "hypothetical" or _is_asked(sentence, quote):
        return "unsure"
    # judged on the quoted part: "write it up, and it also needs X" states X; "I'm off, keep it running" instructs
    return "one_off" if is_instruction(quote, nlp) else "lasting"
