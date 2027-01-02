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


# B587 v2 (`lasting.read_turn`, a larger model): one call restates a claim so that it stands alone and names its kind;
# a second, asked in three orders, separates a statement that holds from a request that is used up once done.
FACT_KINDS: dict[str, str] = {
    "A": "a standing wish or rule for how work is done, shown or approved",
    "B": "what the project or the thing being made is, uses, needs or must do",
    "C": "what the user or team has, owns, lacks, is, or did",
    "D": "the user's settled opinion of a tool, method or idea",
    "E": "a task to do once, a go-ahead, a pick between options, or a next step",
    "F": "a problem, error or state of things at the moment",
    "G": "a verdict on what the assistant just made or said",
    "H": "a question, a guess, or thinking out loud",
    "I": "the claim is not what the message says",
}
LASTING_KINDS = frozenset("ABCD")

SCOPES: dict[str, str] = {
    "asks": "The user is asking for this piece of work to be done, or saying how to do this one piece of work. Once it "
            "is done, the note is used up.",
    "holds": "The user is stating something that stays so after this piece of work is done: a rule for all later work, "
             "a goal, a design choice, something they have or use, or a settled opinion.",
    "passing": "The note only describes the state of things now, a detail mentioned in passing, or something the "
               "assistant or a document said.",
}
SCOPE_ORDERS = (("asks", "holds", "passing"), ("passing", "holds", "asks"), ("holds", "asks", "passing"))
MAX_CHECK_CHARS = 1200


def build_restate_prompt(project_name: str, own_text: str, claim: str, quote: str) -> str:
    kinds = "\n".join(f"  {letter}: {wording}" for letter, wording in FACT_KINDS.items())
    return f"""A user working on the project "{project_name}" typed this to an AI assistant:
\"\"\"{_line(own_text)[:MAX_CHECK_CHARS]}\"\"\"

A first reader noted this possible lasting fact:
claim: {claim}
words it came from: {quote}

Judge it for a memory that a stranger will read in a month without seeing the message.
Reply with one JSON object:
- "fact": the fact as one plain sentence of at most 25 words that a stranger can understand. Say who or what it is about: "The user ..." or "{project_name} ..." or the thing's name. Use only what the message says. If the message does not say what it is about, write null
- "kind": the ONE letter that fits the user's words best:
{kinds}
- "in_a_month": "yes" if it will still be true and useful in a different chat a month later, else "no"

JSON:"""


def build_scope_prompt(project_name: str, own_text: str, fact: str, order: tuple[str, ...]) -> str:
    answers = "\n".join(f"{letter}: {SCOPES[scope]}" for letter, scope in zip("ABC", order))
    return f"""A user working on the project "{project_name}" typed this to an AI assistant:
\"\"\"{_line(own_text)[:MAX_CHECK_CHARS]}\"\"\"

A note was made from it: {fact}

Which describes the user's words behind the note?
{answers}
Answer with one letter."""


def scope_of(raw: str | None, order: tuple[str, ...]) -> str | None:
    letter = (raw or "").strip()[:1].upper()
    return order["ABC".index(letter)] if letter and letter in "ABC" else None
