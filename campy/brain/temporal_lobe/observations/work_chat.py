"""B587: the extraction form for a chat about a project (a coding agent, a design session).

The personal-chat form asks for a person's life facts. A work chat holds few facts, mostly about two things: the user
(preferences, standing rules, what they have) and the project (how it works, what was decided). This form offers those
two subjects by role, and asks for each claim whether it will still matter in another chat. The reply is a list of
candidates: `entity_resolved` confirms every subject, quote and value by rule, and `durability.decide` can only lower
the model's judgement. Used only when the turn's session works on exactly one project.
"""

from __future__ import annotations

import re

from campy.brain.temporal_lobe.observations.durability import PASTE_MARK
from campy.brain.temporal_lobe.observations.session_subjects import Project

MAX_PRIOR_CHARS = 300
MAX_KNOWN = 25
MAX_PIECE_WORDS = 90       # a longer message is read in pieces: one reading of a long message finds only a few claims
MAX_PIECES = 6

# The closed answers of the second look, and whether that kind of statement outlives the chat.
CHECK_KINDS: dict[str, tuple[bool, str]] = {
    "A": (True, "how the user likes work done, shown or approved, even when put as a request"),
    "B": (True, "what the project or the thing being made is, uses, needs or must do"),
    "C": (True, "what the user or team has, owns, lacks, is, or did"),
    "D": (True, "the user's settled opinion of a tool, method or idea"),
    "E": (False, "a task to do once, a go-ahead, or a next step"),
    "F": (False, "a problem, error or state of things at the moment"),
    "G": (False, "a verdict on what the assistant just made or said"),
    "H": (False, "a question, a guess, or thinking out loud"),
    "I": (False, "the claim says something the message does not"),
}

SYSTEM_PROMPT = (
    "You read one message a person typed to an AI assistant while working on a project, and list the claims in it, "
    "saying for each whether it will still matter in a different chat weeks later. Most messages have no lasting "
    "claim. Reply with a JSON array and nothing else."
)


def _line(text: str) -> str:
    return " ".join((text or "").split()).replace('"""', "'''")


def pieces(own_text: str) -> list[str]:
    """The message cut at line and sentence ends into runs of at most about MAX_PIECE_WORDS words. Every piece is a
    verbatim span; text past MAX_PIECES pieces is not read."""
    units = [u for u in re.split(r"(?<=\n)|(?<=[.?!]\s)", own_text) if u]
    out: list[str] = []
    for unit in units:
        if out and len(out[-1].split()) + len(unit.split()) <= MAX_PIECE_WORDS:
            out[-1] += unit
        else:
            out.append(unit)
    return [p.strip() for p in out if re.search(r"\w", p.replace(PASTE_MARK, ""))][:MAX_PIECES]


def build_prompt(project: Project, own_text: str, *, prior: list[str], known: list[str], date: str | None) -> str:
    prior_block = "\n".join(f"- {_line(p)[:MAX_PRIOR_CHARS]}" for p in prior[-3:] if _line(p)) or "(none)"
    names = f"{project.name}" + (f" (also called {', '.join(project.aliases)})" if project.aliases else "")
    known_block = ", ".join(known[:MAX_KNOWN]) or "(none)"
    return f"""PROJECT: {names}
OTHER KNOWN NAMES IN THIS MESSAGE: {known_block}
DATE: {date or "unknown"}

THE USER'S EARLIER MESSAGES (only to understand the message; take no claims from them):
{prior_block}

MESSAGE FROM THE USER ({PASTE_MARK} marks text that was not theirs):
\"\"\"{_line(own_text)}\"\"\"

List the claims the user makes in the MESSAGE: every lasting one first, then at most 2 one_off ones. For each:
- "quote": the shortest run of words in the MESSAGE that states it, copied exactly, spelling mistakes included
- "subject": "user" (what the user wants, likes, has, lacks, does), "project" (how the project or the thing being made works or should be, what it uses, its rules and decisions), or a name written in the MESSAGE
- "predicate": did | has_attribute | is_a | located_in | owns | relates_to | prefers | plans | changed_to
- "object_text": the claim in at most 15 plain words that make sense without the chat. For has_attribute write "name: value", for example "graph database: Neo4j" or "job: nurse"
- "object_entity": a proper name in the claim, copied from the MESSAGE, or null
- "object_kind": what kind of thing object_entity is, one noun, or null
- "polarity": asserted | negated | hypothetical | planned
- "time": the time words in the MESSAGE, or null
- "durability": one of
    "lasting": someone starting a new chat in a month should know it. How the user likes work done or shown; a standing rule; a decision about what the project is, uses or must do; what the user or team has, owns, lacks, is, or thinks of a tool
    "one_off": about this chat only. A request, a go-ahead, a pick between options just offered, a next step, a bug or problem happening now, a reaction to the assistant's last answer or output
    "unsure"
- "confidence": 0.0 to 1.0

How to tell them apart:
- "run the tests", "yes, do that", "fix the bug and push it": one_off, predicate "plans", subject "user"
- "always show me the diff first", "these tables are hard to read, use charts": lasting, predicate "prefers", subject "user" (how work should be done or shown)
- "we have two test servers", "I can't install software here": lasting, subject "user"
- "it has to work offline", "make it small enough to hold": lasting, subject "project"
- "it keeps crashing", "that one looks better", "stop explaining and do it": one_off
Never turn a question into a claim. Never guess what the user probably thinks. If the MESSAGE makes no claim, reply [].

JSON array:"""


# The second look asks the same closed question with the answers listed in three orders. A small model leans on the
# position of an answer when it is not sure, so a claim it is sure of gets a lasting kind in every order.
CHECK_ORDERS = ("ABCDEFGHI", "IHGFEDCBA", "EAFBGCHDI")


def build_check_prompt(sentence: str, quote: str, claim: str, order: str) -> str:
    """Which kind of statement one claim is, from a closed list shown in `order` and lettered afresh. It sees only the
    sentence the claim was taken from: a question elsewhere in the message made plain statements look like questions."""
    kinds = "\n".join(f"{letter}: {CHECK_KINDS[kind][1]}" for letter, kind in zip(CHECK_ORDERS[0], order))
    return f"""A user typed this message to an AI assistant while working on a project:
\"\"\"{_line(sentence)}\"\"\"

This claim was taken from it:
1. claim: {_line(claim)} | words: {_line(quote)}

For the claim, pick the ONE letter that fits best:
{kinds}

Reply with only a JSON object from claim number to letter, for example {{"1": "E"}}.
JSON:"""


def says_lasting(raw: str | None, order: str) -> bool:
    """Did this answer pick a lasting kind? Anything unreadable is a no."""
    m = re.search(r"\"1\"\s*:\s*\"([A-I])\"", raw or "")
    return bool(m) and CHECK_KINDS[order[CHECK_ORDERS[0].index(m.group(1))]][0]
