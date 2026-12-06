"""Tests for structural advice/recommendation routing in ask.py."""
from dataclasses import dataclass, field
from campy.brain.thalamus import ask as ask_mod
from campy.brain.thalamus.graph_vote import is_preference_query


@dataclass
class _Section:
    section_type: str
    content: list = field(default_factory=list)


@dataclass
class _Bundle:
    sections: list = field(default_factory=list)


def test_is_preference_query_matches_advice_and_skips_factual():
    assert is_preference_query("Can you suggest a hotel for my upcoming trip to Miami?")
    assert is_preference_query("I'm anxious about getting around Tokyo. Any helpful tips?")
    assert is_preference_query("I'm trying to decide whether to buy a NAS device now or wait. What do you think?")
    assert is_preference_query("Any suggestions on what to do in Denver?")
    assert is_preference_query("Should I upgrade my camera lens?")
    # Factual / abstention queries must stay False
    assert not is_preference_query("What did I bake for my uncle's birthday party?")
    assert not is_preference_query("How many fish are there in total in both of my aquariums?")
    assert not is_preference_query("Where did I attend the religious activity last week?")


def test_bundle_to_prompt_routes_advice_only_when_nonempty_and_enabled():
    nonempty = _Bundle(sections=[_Section("semantic", [{"text": "User prefers rooftop pools"}])])
    empty = _Bundle(sections=[_Section("semantic", [])])

    # Advice query + non-empty bundle -> advice instruction
    p_adv = ask_mod._bundle_to_prompt(nonempty, "Can you suggest a hotel for Miami?", {"ask": {"advice_routing": True}})
    assert ask_mod._ANSWER_INSTRUCTION_ADVICE in p_adv
    assert ask_mod._ANSWER_INSTRUCTION_CITE not in p_adv

    # Factual query + non-empty bundle -> strict cite instruction (unchanged)
    p_fact = ask_mod._bundle_to_prompt(nonempty, "What did I bake for my uncle's birthday?", {"ask": {"advice_routing": True}})
    assert ask_mod._ANSWER_INSTRUCTION_CITE in p_fact
    assert ask_mod._ANSWER_INSTRUCTION_ADVICE not in p_fact

    # Advice query + empty bundle -> explicit empty-memory abstention
    p_empty = ask_mod._bundle_to_prompt(empty, "Can you suggest a hotel for Miami?", {"ask": {"advice_routing": True}})
    assert "No relevant context was found in memory" in p_empty

    # Flag OFF -> falls back to strict cite instruction
    p_off = ask_mod._bundle_to_prompt(nonempty, "Can you suggest a hotel for Miami?", {"ask": {"advice_routing": False}})
    assert ask_mod._ANSWER_INSTRUCTION_CITE in p_off
    assert ask_mod._ANSWER_INSTRUCTION_ADVICE not in p_off
