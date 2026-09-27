"""Vectorized similarity (WI-2.6): batch_cosine_similarity must match the pure-Python function."""

from __future__ import annotations

import random
import struct
import time

import pytest

from app.services.embedding_service import batch_cosine_similarity, cosine_similarity


def _pack(values: list[float]) -> bytes:
    return struct.pack(f"{len(values)}f", *values)


def _random_vector(dim: int, seed: int) -> bytes:
    rng = random.Random(seed)
    return _pack([rng.uniform(-1.0, 1.0) for _ in range(dim)])


def test_matches_the_pure_python_function_pairwise_on_a_fixture() -> None:
    query = _random_vector(16, seed=1)
    candidates = [_random_vector(16, seed=i) for i in range(50)]

    batch = batch_cosine_similarity(query, candidates)
    pairwise = [cosine_similarity(query, c) for c in candidates]

    assert batch == pytest.approx(pairwise)


def test_produces_the_same_top_k_ranking_as_the_pure_python_loop() -> None:
    query = _random_vector(32, seed=42)
    candidates = [(i, _random_vector(32, seed=i)) for i in range(500)]

    batch_scores = batch_cosine_similarity(query, [emb for _, emb in candidates])
    batch_ranked = sorted(
        ((score, cid) for score, (cid, _) in zip(batch_scores, candidates, strict=True)),
        reverse=True,
    )[:10]

    loop_scored = [(cosine_similarity(query, emb), cid) for cid, emb in candidates]
    loop_ranked = sorted(loop_scored, reverse=True)[:10]

    assert [cid for _, cid in batch_ranked] == [cid for _, cid in loop_ranked]


def test_empty_candidates_returns_an_empty_list() -> None:
    query = _random_vector(8, seed=1)
    assert batch_cosine_similarity(query, []) == []


def test_a_dimension_mismatch_scores_minus_one_like_the_pairwise_function() -> None:
    query = _random_vector(16, seed=1)
    wrong_dim = _random_vector(8, seed=2)
    scores = batch_cosine_similarity(query, [wrong_dim])
    assert scores == [cosine_similarity(query, wrong_dim)] == [-1.0]


def test_a_zero_vector_scores_minus_one_like_the_pairwise_function() -> None:
    query = _random_vector(16, seed=1)
    zero = _pack([0.0] * 16)
    scores = batch_cosine_similarity(query, [zero])
    assert scores == [cosine_similarity(query, zero)] == [-1.0]


def test_a_zero_query_scores_minus_one_for_every_candidate() -> None:
    query = _pack([0.0] * 16)
    candidates = [_random_vector(16, seed=i) for i in range(5)]
    assert batch_cosine_similarity(query, candidates) == [-1.0] * 5


def test_mixed_dimensions_only_the_matching_ones_are_scored() -> None:
    query = _random_vector(16, seed=1)
    matching = _random_vector(16, seed=2)
    mismatched = _random_vector(8, seed=3)
    scores = batch_cosine_similarity(query, [matching, mismatched])
    assert scores[0] == pytest.approx(cosine_similarity(query, matching))
    assert scores[1] == -1.0


def test_at_least_ten_times_faster_than_the_pure_python_loop_on_five_thousand_vectors() -> None:
    dim = 384  # a realistic embedding width (e.g. nomic-embed-text)
    query = _random_vector(dim, seed=1)
    candidates = [_random_vector(dim, seed=i) for i in range(5000)]

    start = time.perf_counter()
    [cosine_similarity(query, c) for c in candidates]
    loop_seconds = time.perf_counter() - start

    start = time.perf_counter()
    batch_cosine_similarity(query, candidates)
    batch_seconds = time.perf_counter() - start

    assert batch_seconds > 0
    assert loop_seconds / batch_seconds >= 10
