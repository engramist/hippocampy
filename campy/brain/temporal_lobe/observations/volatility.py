"""
#603: how fast what a user turn states can go out of date, by rule.

`classify_volatility(text)` gives one shelf-life class for a user turn:

- ``"fast"``: tools, a tech stack, a project's phase or status, a sprint
  ("my main coding agent right now is Cursor", "campy stores its graph in
  Kuzu DB", "the billing migration is in its pilot phase").
- ``"medium"``: roles, who someone reports to, plans, what someone is
  training for, what they drive, where they live or work
  ("I just started as product lead", "my manager is Dana",
  "we're planning to move to Boise").
- ``"never"``: history, things that happened and cannot change
  ("I was born in Pocatello", "I graduated in 2004", "we spent our 2024
  anniversary trip in Lisbon"). A credential is the exception: "I earned
  my PMP in 2022" happened, but it also says whether it is still held, and
  certifications lapse, so it is "medium".
- ``None``: no rule matched. Nothing is hedged for an unclassified turn: a
  false "may be out of date" on a settled fact is the failure the #603 guard
  bucket measures, so the rule only speaks when it is sure.

A turn that states several things takes the most volatile class found
(fast, then medium, then never). The class is computed once, at capture, and
stored on the Message (`campy:volatility`); the bundle only reads it
(PRINCIPLES 3: the rule decides, the model never guesses the shelf life).
`turn_origin.backfill_volatility` applies the same rule to an older store.

Shelf lives per class live in config (`[freshness] fast_days`,
`medium_days`); "never" has none.
"""

from __future__ import annotations

import re

__all__ = ["VOLATILITY_CLASSES", "classify_volatility"]

VOLATILITY_CLASSES = ("fast", "medium", "never")

_I = re.IGNORECASE

# Tools, stacks, project status: weeks to a few months.
_FAST = [
    re.compile(p, _I) for p in (
        r"\b(?:right\s+now|currently|these\s+days|at\s+the\s+moment|for\s+now)\b",
        r"\b(?:is|are)\s+now\s+(?:on|in|using|running|built\s+on)\b",
        r"\b(?:the\s+)?(?:graph|vector|data)\s*(?:store|base|db)\s+is\b",
        (r"\b(?:uses?|using|switched\s+to|moved\s+to|migrated\s+to|runs?\s+on|running\s+on|built\s+on|stores?\s+\w+(?:\s+\w+){0,4}\s+in)\b"
        r"(?=[^.?!]*\b(?:DB|database|store|framework|library|stack|SDK|API|model|agent|editor|IDE|tool|server|"
        r"cloud|runtime|version|plugin|extension|language)\b)"),
        r"\b(?:DB|database|framework|library|stack|SDK|editor|IDE)\b[^.?!]*\b(?:we|I)\s+(?:use|run|picked|chose)\b",
        r"\bmy\s+(?:main|go-to|default|primary)\s+(?:coding\s+)?(?:agent|tool|editor|IDE|model|setup|stack|laptop|phone)\b",
        r"\b(?:is|are)\s+in\s+(?:its|their|the)\s+(?:\w+\s+)?(?:phase|stage)\b",
        r"\b(?:pilot|beta|alpha|rollout|discovery|planning)\s+(?:phase|stage)\b",
        r"\b(?:status|blocked\s+on|waiting\s+on)\b",
        r"\b(?:current|this)\s+sprint\b",
    )
]

# Roles, relationships at work, plans, ongoing activities, possessions, where
# one lives or works: months to a year or two.
_MEDIUM = [
    re.compile(p, _I) for p in (
        # Credentials lapse: "earned my PMP in 2022" is history as an event but
        # a claim about now ("is it current?"), so it outranks the history rule.
        (r"\b(?:certification|certified|certificate|licen[cs]e|licensed|permit|clearance|accreditation|"
         r"PMP|CPA|CISSP|CFA)\b"),
        r"\b(?:started|starting)\s+as\b",
        r"\bmy\s+(?:new\s+)?(?:role|title|position|job|manager|boss|team|lead|landlord|coach|doctor|dentist)\s+(?:is|are)\b",
        (r"\bI(?:'m|\s+am)\s+(?:now\s+)?(?:the|a|an)\s+(?:\w+\s+){0,3}(?:lead|manager|engineer|director|designer|"
        r"analyst|owner|member|chair|president|captain|volunteer|intern|consultant|architect|PM)\b"),
        r"\bI\s+(?:work|live)\s+(?:at|in|for|on)\b",
        (r"\bI(?:'m|\s+am)\s+(?:working|living|coordinating|leading|running|managing|training|studying|"
        r"learning|building|planning|saving)\b"),
        r"\b(?:we're|we\s+are|I'm|I\s+am|I've\s+been|we've\s+been)\s+(?:planning|thinking\s+about|hoping|going)\s+to\b",
        r"\b(?:plan|plans|planning)\s+to\b", r"\bnext\s+(?:summer|spring|fall|autumn|winter|year)\b",
        r"\bI\s+(?:drive|own|rent|have)\s+(?:a|an|the|two|three)\b",
        r"\b(?:meets?|meeting)\s+(?:on|every)\b", (r"\bevery\s+(?:week|month|monday|tuesday|wednesday|thursday|"
        r"friday|saturday|sunday)\b"),
    )
]

# Completed history: settled once it happened.
_NEVER = [
    re.compile(p, _I) for p in (
        r"\b(?:was|were)\s+born\b",
        (r"\b(?:graduated|got\s+married|married\s+on|earned|ran\s+my\s+first|finished\s+my\s+first|retired\s+in|"
        r"passed\s+away|died)\b"),
        r"\bmy\s+first\s+\w+(?:\s+\w+){0,3}\s+was\b",
        r"\b(?:spent|took|went\s+on)\s+our\b[^.?!]*\b(?:trip|honeymoon|vacation|holiday)\b",
        r"\b(?:in|back\s+in)\s+(?:19|20)\d\d\b",
    )
]


def _any(patterns, text: str) -> bool:
    return any(p.search(text) for p in patterns)


def classify_volatility(text: str | None) -> str | None:
    """The shelf-life class of a user turn: "fast" | "medium" | "never" | None."""
    if not text or not str(text).strip():
        return None
    t = " ".join(str(text).split())
    if _any(_FAST, t):
        return "fast"
    if _any(_MEDIUM, t):
        return "medium"
    if _any(_NEVER, t):
        return "never"
    return None
