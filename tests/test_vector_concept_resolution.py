"""Tests for read-only Vector -> RDF Concept resolution in question_analysis."""
from unittest.mock import AsyncMock, patch
import pytest

from campy.brain.thalamus import question_analysis as qa


def _fake_lexicon():
    return qa.QuestionLexicon(
        index={
            "user": ("c_user",),
            "activity": ("c_act",),
            "episcopal church": ("c_episcopal",),
            "baking class": ("c_baking",),
            "museum": ("c_museum",),
            "question": ("c_question",),
        },
        labels={
            "c_user": "User",
            "c_act": "activity",
            "c_episcopal": "Episcopal Church",
            "c_baking": "baking class",
            "c_museum": "museum",
            "c_question": "question",
        },
        kinds={"episcopal church": ("c_episcopal",)},
        kind_labels={"c_episcopal": "Episcopal Church"},
        persons={"user": "c_user"},
    )


def test_strip_date_prefix():
    assert qa._strip_date_prefix("[Question date: 2023-04-06] Where did I go?") == "Where did I go?"
    assert qa._strip_date_prefix("Where did I go?") == "Where did I go?"


@pytest.mark.asyncio
async def test_fallback_resolves_semantic_concept_when_exact_is_generic():
    lex = _fake_lexicon()
    # Deterministic orthogonal-ish 3D embeddings: query aligns with Episcopal Church (0.45), not museum (0.10)
    vecs = {
        "Where did I attend the religious activity last week?": [1.0, 0.0, 0.0],
        "Episcopal Church": [0.45, 0.893, 0.0],
        "baking class": [0.05, 0.0, 0.998],
        "museum": [0.10, 0.995, 0.0],
    }

    with (
        patch.object(qa, "load_lexicon", new=AsyncMock(return_value=lex)),
        patch("campy.brain.hippocampus.graph.gateway.get_gateway", return_value=object()),
        patch("campy.brain.hippocampus.graph.embeddings.embed", side_effect=lambda t, **kw: vecs[t]),
        patch("campy.brain.hippocampus.graph.embeddings.embed_batch", side_effect=lambda ts, **kw: [vecs[t] for t in ts]),
    ):
        res = await qa.analyse_for_bundle(
            object(),
            "[Question date: 2023-04-06] Where did I attend the religious activity last week?",
            config={"retrieval": {"first_person_subject": True, "vector_concept_resolution": True}},
        )

    assert res is not None
    ids = [c["id"] for c in res.concepts]
    assert "c_episcopal" in ids
    assert "c_question" not in ids
    ep = next(c for c in res.concepts if c["id"] == "c_episcopal")
    assert ep["source"] == "vector_concept"
    assert ep["role"] == "kind"


@pytest.mark.asyncio
async def test_augment_mode_ignores_moderate_noise_when_strong_exact_exists():
    lex = _fake_lexicon()
    # Query matches exact 'baking class'; museum has 0.42 (< 0.50 strict augment threshold) -> must NOT be added
    vecs = {
        "When did I attend the baking class?": [1.0, 0.0, 0.0],
        "Episcopal Church": [0.10, 0.995, 0.0],
        "baking class": [0.95, 0.312, 0.0],
        "museum": [0.42, 0.907, 0.0],
    }

    with (
        patch.object(qa, "load_lexicon", new=AsyncMock(return_value=lex)),
        patch("campy.brain.hippocampus.graph.gateway.get_gateway", return_value=object()),
        patch("campy.brain.hippocampus.graph.embeddings.embed", side_effect=lambda t, **kw: vecs[t]),
        patch("campy.brain.hippocampus.graph.embeddings.embed_batch", side_effect=lambda ts, **kw: [vecs[t] for t in ts]),
    ):
        res = await qa.analyse_for_bundle(
            object(),
            "When did I attend the baking class?",
            config={"retrieval": {"first_person_subject": True, "vector_concept_resolution": True}},
        )

    assert res is not None
    ids = [c["id"] for c in res.concepts]
    assert "c_baking" in ids
    assert "c_museum" not in ids


@pytest.mark.asyncio
async def test_flag_off_disables_vector_concept_resolution():
    lex = _fake_lexicon()
    with (
        patch.object(qa, "load_lexicon", new=AsyncMock(return_value=lex)),
        patch("campy.brain.hippocampus.graph.gateway.get_gateway", return_value=object()),
        patch("campy.brain.hippocampus.graph.embeddings.embed", side_effect=AssertionError("should not embed")),
    ):
        res = await qa.analyse_for_bundle(
            object(),
            "Where did I attend the religious activity last week?",
            config={"retrieval": {"first_person_subject": True, "vector_concept_resolution": False}},
        )

    assert res is not None
    assert "c_episcopal" not in [c["id"] for c in res.concepts]


@pytest.mark.asyncio
async def test_embedding_failure_degrades_gracefully():
    lex = _fake_lexicon()
    with (
        patch.object(qa, "load_lexicon", new=AsyncMock(return_value=lex)),
        patch("campy.brain.hippocampus.graph.gateway.get_gateway", return_value=object()),
        patch("campy.brain.hippocampus.graph.embeddings.embed", side_effect=RuntimeError("offline")),
    ):
        res = await qa.analyse_for_bundle(
            object(),
            "Where did I attend the religious activity last week?",
            config={"retrieval": {"first_person_subject": True, "vector_concept_resolution": True}},
        )

    assert res is not None
    assert "c_act" in [c["id"] for c in res.concepts]
