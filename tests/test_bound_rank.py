"""Tests for bound retrieval: instrument ranges, restricted ranking, and sibling expansion (R5)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import numpy as np
import pytest
from legal_rag_router import Router
from legal_rag_router.concepts import PRIOR_FLAGS
from legal_rag_router.coordinate import Coordinate as RouterCoordinate
from legal_rag_router.discovery import DEFAULT_DISCOVERY
from legal_rag_router.result import Candidate, NextAction, RouteResult, RouteStatus
from legal_rag_verifier.premise import Passage, PassageKind, Premise

if TYPE_CHECKING:
    from tests.test_pipeline import POLICY, CountingStore, of, receipt, run
    from tests.test_pipeline_fakes import FakeRotation
else:
    from test_pipeline import POLICY, CountingStore, of, receipt, run
    from test_pipeline_fakes import FakeRotation

from chapterverse.bound_rank import (
    InstrumentRanges,
    build_instrument_ranges,
    expand_siblings,
    parse_sibling_range,
    rank_sections,
    split_subqueries,
)
from chapterverse.contracts import (
    RouteEvent,
    SourcesEvent,
    TemporalStatus,
    TextStore,
    Window,
    canonical_json,
)
from chapterverse.dense.embed import load_model
from chapterverse.dense.retriever import DenseRetriever
from chapterverse.dense.store import BinaryInt8Store
from chapterverse.pipeline import (
    TOP_SECTION_WINDOWS,
    UNTRIMMED_MAX_CHARS,
    Pipeline,
    _premise_passage,
    select_ranked_windows,
)
from chapterverse.store import open_store
from chapterverse.store.manifest import sha256_file
from chapterverse.windows import build_windows


def _get_concepts(router: Router) -> Any:
    return getattr(router, "concepts", None) or getattr(router, "_concepts", None)


@pytest.fixture
def store(fixture_text_store: TextStore) -> CountingStore:
    return CountingStore(fixture_text_store)


def _make_dummy_store(
    tmp_path: Path,
    vectors: np.ndarray,
    corpus_id: str = "test-corpus-id-1234",
    snapshot: str = "2026-09-28",
    first_instrument_doc: int | None = None,
) -> BinaryInt8Store:
    count, dim = vectors.shape
    max_abs = np.max(np.abs(vectors), axis=0).astype(np.float32)
    scales = max_abs / 127.0
    scales[scales == 0] = 1.0
    scales_f32 = scales.astype(np.float32)

    q = np.clip(np.round(vectors / scales), -127, 127).astype(np.int8)
    bits = vectors > 0
    codes = np.packbits(bits, axis=-1, bitorder="little").astype(np.uint8)

    tmp_path.mkdir(parents=True, exist_ok=True)
    vecs_file = tmp_path / "vectors.i8"
    codes_file = tmp_path / "codes.bin"
    scales_file = tmp_path / "scales.f32"
    manifest_file = tmp_path / "dense-manifest.json"

    vecs_file.write_bytes(q.tobytes())
    codes_file.write_bytes(codes.tobytes())
    scales_file.write_bytes(scales_f32.tobytes())

    files_info = {
        "codes.bin": {"sha256": sha256_file(codes_file), "size": codes_file.stat().st_size},
        "scales.f32": {"sha256": sha256_file(scales_file), "size": scales_file.stat().st_size},
        "vectors.i8": {"sha256": sha256_file(vecs_file), "size": vecs_file.stat().st_size},
    }

    manifest = {
        "format_version": 1,
        "kind": "chapterverse-dense-index",
        "model": "bge-small-en-v1.5",
        "revision": "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a",
        "dim": dim,
        "count": count,
        "corpus_id": corpus_id,
        "snapshot": snapshot,
        "first_instrument_doc": count if first_instrument_doc is None else first_instrument_doc,
        "quantisation": "int8_scalar_per_dim+binary_sign",
        "files": files_info,
    }
    manifest_file.write_bytes(canonical_json(manifest))
    return BinaryInt8Store.open(tmp_path, corpus_id=corpus_id)


# ---------------------------------------------------------------------- 1. Instrument Ranges


def test_instrument_ranges_build(fixture_router: Router) -> None:
    concepts = _get_concepts(fixture_router)
    ranges_map = build_instrument_ranges(concepts)
    assert len(ranges_map) > 0
    assert "uk/ukpga/1996/18" in ranges_map
    first, end = ranges_map["uk/ukpga/1996/18"]
    assert first < end
    assert first >= 0
    assert end <= concepts.first_instrument_doc


def test_instrument_ranges_background_ready(fixture_router: Router) -> None:
    concepts = _get_concepts(fixture_router)
    ranges = InstrumentRanges()
    assert bool(ranges.ready) is False
    assert ranges.get("uk/ukpga/1996/18") is None

    thread = ranges.start_background_build(concepts)
    thread.join(timeout=5.0)
    assert bool(ranges.ready) is True

    got = ranges.get("uk/ukpga/1996/18")
    assert got is not None
    assert got[0] < got[1]
    assert ranges.get("uk/ukpga/9999/99") is None
    assert ranges.memory_bytes() > 0


# ---------------------------------------------------------------------- 2. BM25F Restricted Ranking


def test_rank_sections_bm25f(fixture_router: Router) -> None:
    concepts = _get_concepts(fixture_router)
    ranges = build_instrument_ranges(concepts)

    results = rank_sections(
        "dismissal capability conduct redundancy",
        "uk/ukpga/1996/18",
        concepts=concepts,
        ranges=ranges,
        dense=None,
    )
    assert len(results) > 0
    scores = [score for _, score in results]
    assert scores == sorted(scores, reverse=True)
    coords = [coord for coord, _ in results]
    assert all(c.startswith("uk/ukpga/1996/18") for c in coords)
    # Section 98 is about dismissal capability, conduct, redundancy
    assert any("s98" in c for c in coords)


def test_rank_sections_empty_or_missing(fixture_router: Router) -> None:
    concepts = _get_concepts(fixture_router)
    ranges = build_instrument_ranges(concepts)
    assert rank_sections("", "uk/ukpga/1996/18", concepts=concepts, ranges=ranges) == []
    assert rank_sections("dismissal", "uk/ukpga/9999/99", concepts=concepts, ranges=ranges) == []


# ---------------------------------------------------------------------- 3. RRF with Dense Scorer


def test_rank_sections_rrf_dense(fixture_router: Router) -> None:
    concepts = _get_concepts(fixture_router)
    ranges = build_instrument_ranges(concepts)
    start_doc, end_doc = ranges["uk/ukpga/1996/18"]
    num_provisions = end_doc - start_doc

    fake_scores = np.zeros(num_provisions, dtype=np.float32)
    fake_scores[1] = 10.0  # high dense score for provision doc at start_doc + 1
    fake_scores[0] = 5.0

    mock_store = MagicMock()
    mock_store.score_rows.return_value = fake_scores

    mock_embedder = MagicMock()
    mock_embedder.embed_query.return_value = np.zeros(384, dtype=np.float32)

    mock_dense = MagicMock()
    mock_dense.store = mock_store
    mock_dense.embedder = mock_embedder

    fused = rank_sections(
        "dismissal",
        "uk/ukpga/1996/18",
        concepts=concepts,
        ranges=ranges,
        dense=mock_dense,
        rrf_k=60,
    )
    assert len(fused) > 0
    scores = [score for _, score in fused]
    assert scores == sorted(scores, reverse=True)


# ------------------------------------------------ 4. score_rows matches rescore


def test_score_rows_matches_rescore(tmp_path: Path) -> None:
    np.random.seed(42)
    dim = 384
    n = 50
    vecs = np.random.randn(n, dim).astype(np.float32)
    store = _make_dummy_store(tmp_path, vecs)

    query = np.random.randn(dim).astype(np.float32)

    start = 10
    end = 35
    scores = store.score_rows(query, start, end)
    assert len(scores) == end - start

    # Rescore equivalent: candidate rows dequantised and dot-producted with query
    cand_vecs = store._vectors[start:end].astype(np.float32)
    expected = (cand_vecs * store._scales).dot(query)

    assert np.allclose(scores, expected, atol=1e-5)

    # Inverted or empty slice returns empty
    assert len(store.score_rows(query, 10, 10)) == 0
    assert len(store.score_rows(query, 20, 10)) == 0


# ---------------------------------------------------------------------- 5. select_ranked_windows


def _make_window(
    coord: str,
    text: str,
    num: int = 1,
    status: TemporalStatus = TemporalStatus.IN_FORCE,
) -> Window:
    return Window(
        passage_id=f"P{num}",
        coordinate=coord,
        heading="Section heading",
        text=text,
        status=status,
        version_date="2026-07-29",
        source_url=f"https://example.com/{coord}",
    )


def test_select_ranked_windows_order_budget_cap() -> None:
    query = "liability limitation period"
    # Windows in section s1, s2, s3
    w_s1_1 = _make_window("uk/ukpga/1980/58/s1", "general provisions for actions", num=1)
    w_s2_1 = _make_window("uk/ukpga/1980/58/s2", "limitation period for actions in tort", num=2)
    w_s2_2 = _make_window("uk/ukpga/1980/58/s2/1", "further details on tort liability", num=3)
    w_s3_1 = _make_window("uk/ukpga/1980/58/s3", "special time limits", num=4)

    all_windows = [w_s1_1, w_s2_1, w_s2_2, w_s3_1]

    # Rank s2 first, s3 second, s1 last
    ranked = [
        ("uk/ukpga/1980/58/s2", 0.9),
        ("uk/ukpga/1980/58/s3", 0.5),
        ("uk/ukpga/1980/58/s1", 0.1),
    ]

    # With cap = 2: should select windows from s2
    selection = select_ranked_windows(all_windows, ranked, query, budget_tokens=1500, max_windows=2)
    assert selection.strategy == "ranked"
    assert len(selection.windows) == 2
    # Document order preserved in final output: s2 comes before s2/1
    coords = [w.coordinate for w in selection.windows]
    assert coords == ["uk/ukpga/1980/58/s2", "uk/ukpga/1980/58/s2/1"]
    assert [w.passage_id for w in selection.windows] == ["P1", "P2"]


def test_select_ranked_windows_highlight_first_within_section() -> None:
    query = "limitation tort"
    # In section s2, w2 has lexical match for query terms, w1 does not
    w1 = _make_window("uk/ukpga/1980/58/s2", "nothing matching here at all", num=1)
    w2 = _make_window("uk/ukpga/1980/58/s2/1", "the limitation period for tort is six years", num=2)

    ranked = [("uk/ukpga/1980/58/s2", 1.0)]
    selection = select_ranked_windows([w1, w2], ranked, query, budget_tokens=1500, max_windows=1)
    assert len(selection.windows) == 1
    # Highlighted window w2 was picked first
    assert selection.windows[0].coordinate == "uk/ukpga/1980/58/s2/1"
    assert selection.windows[0].highlight is not None


def test_rank_sections_scotland_prior_demotion(fixture_router: Router) -> None:
    """R7: a Scotland-flagged section is demoted, and not demoted when query names Scotland."""
    raw_concepts = _get_concepts(fixture_router)
    ranges = build_instrument_ranges(raw_concepts)
    start_doc, _end_doc = ranges["uk/ukpga/1996/18"]

    # Let doc 1 (s98) have the scotland flag set
    scotland_bit = 1 << PRIOR_FLAGS.index("scotland")

    class ScotlandConceptProxy:
        def __init__(self, target: Any) -> None:
            self._target = target

        def prior(self, doc_id: int) -> tuple[int, int]:
            flags, deg = self._target.prior(doc_id)
            if doc_id == start_doc + 1:  # s98
                flags |= scotland_bit
            return flags, deg

        def __getattr__(self, name: str) -> Any:
            return getattr(self._target, name)

    concepts: Any = ScotlandConceptProxy(raw_concepts)

    # Without Scotland in query: s98 is demoted by Scotland penalty
    results_no_scotland = rank_sections(
        "dismissal capability conduct redundancy",
        "uk/ukpga/1996/18",
        concepts=concepts,
        ranges=ranges,
        dense=None,
    )
    s98_score_demoted = next(score for coord, score in results_no_scotland if "s98" in coord)

    # With Scotland in query: Scotland penalty is lifted
    results_with_scotland = rank_sections(
        "dismissal capability conduct redundancy in Scotland",
        "uk/ukpga/1996/18",
        concepts=concepts,
        ranges=ranges,
        dense=None,
    )
    s98_score_lifted = next(score for coord, score in results_with_scotland if "s98" in coord)

    # Score is higher when lifted than when demoted
    assert s98_score_lifted > s98_score_demoted
    penalty = DEFAULT_DISCOVERY.prior_penalties[PRIOR_FLAGS.index("scotland")]
    assert abs(s98_score_demoted - s98_score_lifted * penalty) < 1e-4

    # Also test with 'scottish'
    results_scottish = rank_sections(
        "scottish dismissal capability conduct redundancy",
        "uk/ukpga/1996/18",
        concepts=concepts,
        ranges=ranges,
        dense=None,
    )
    s98_score_scottish = next(score for coord, score in results_scottish if "s98" in coord)
    assert abs(s98_score_scottish - s98_score_lifted) < 1e-4


def test_select_ranked_windows_rounds_on_fixture(fixture_text_store: TextStore) -> None:
    """R8: window allocation over ranked sections runs in three rounds on fixture."""
    rows = fixture_text_store.get("uk/ukpga/1996/18")
    premise = Premise.from_records(rows)
    all_windows = build_windows(premise, rows)
    assert len(all_windows) > 20

    # s123 has 9 windows, s122 has 6 windows, s98 has 5 windows
    ranked = [
        ("uk/ukpga/1996/18/s123", 1.0),
        ("uk/ukpga/1996/18/s122", 0.8),
        ("uk/ukpga/1996/18/s98", 0.6),
    ]

    # Test with max_windows = 5:
    # Round 1: s123 gets up to TOP_SECTION_WINDOWS (3) windows
    # Round 2: s122 gets 1 window, s98 gets 1 window (total 5 -> cap reached)
    sel5 = select_ranked_windows(
        all_windows,
        ranked,
        "compensatory award calculation",
        budget_tokens=5000,
        max_windows=5,
    )
    assert sel5.strategy == "ranked"
    assert len(sel5.windows) == 5

    s123_windows = [w for w in sel5.windows if "s123" in w.coordinate]
    s122_windows = [w for w in sel5.windows if "s122" in w.coordinate]
    s98_windows = [w for w in sel5.windows if "s98" in w.coordinate]

    assert len(s123_windows) == TOP_SECTION_WINDOWS  # 3
    assert len(s122_windows) == 1
    assert len(s98_windows) == 1

    # Store order preserved: s98 comes before s122, which comes before s123
    all_coords = [w.coordinate for w in all_windows]
    coords = [w.coordinate for w in sel5.windows]
    assert coords == sorted(coords, key=all_coords.index)

    # Test with max_windows = 8:
    # Round 1: s123 gets 3 windows
    # Round 2: s122 gets 1 window, s98 gets 1 window (total 5)
    # Round 3: remaining 3 slots go to further windows in rank order:
    #   s123 gets 3 more windows (total 6) -> cap 8 reached
    sel8 = select_ranked_windows(
        all_windows,
        ranked,
        "compensatory award calculation",
        budget_tokens=8000,
        max_windows=8,
    )
    assert len(sel8.windows) == 8
    assert len([w for w in sel8.windows if "s123" in w.coordinate]) == 6
    assert len([w for w in sel8.windows if "s122" in w.coordinate]) == 1
    assert len([w for w in sel8.windows if "s98" in w.coordinate]) == 1


# ------------------------------------------------ 6. Fallback when Ranges not Ready


def test_fallback_when_ranges_not_ready(
    fixture_router: Router,
    store: CountingStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    not_ready_ranker = InstrumentRanges()
    assert not not_ready_ranker.ready

    rotation = FakeRotation([("Provisions quoted [P1].", "stop")])
    pipeline = Pipeline(
        router=fixture_router,
        store=store,
        rotation=rotation,
        policy=POLICY,
        bound_ranker=not_ready_ranker,
    )

    caplog.clear()
    with caplog.at_level(logging.INFO):
        # A whole instrument query where windows exceed budget
        _events1, outcome1 = run(pipeline, "What does the Employment Rights Act 1996 say?")
        assert outcome1.selection in ("lexical", "leading")
        assert "bound ranking not ready or unavailable" in caplog.text

        # Second call: logged once only
        count_before = caplog.text.count("bound ranking not ready or unavailable")
        _events2, outcome2 = run(
            pipeline, "What does the Employment Rights Act 1996 say about terms?"
        )
        assert outcome2.selection in ("lexical", "leading")
        assert caplog.text.count("bound ranking not ready or unavailable") == count_before


# ------------------------------------------------ 7. parse_sibling_range & expand_siblings


@pytest.mark.parametrize(
    ("query", "start", "expected"),
    [
        ("section 172(1)(a) to (d) of the Act", "a", ["a", "d"]),
        ("see paragraph (a)-(d)", "a", ["a", "d"]),
        ("see paragraph (a) - (d)", "a", ["a", "d"]),
        ("sections (a) and (b)", "a", ["a", "b"]),
        ("paragraphs (a), (b) and (c)", "a", ["a", "b", "c"]),
        ("section 98(1) to (3)", "1", ["1", "3"]),
    ],
)
def test_parse_sibling_range(query: str, start: str, expected: list[str]) -> None:
    assert parse_sibling_range(query, start) == expected


def test_expand_siblings_patterns(fixture_text_store: TextStore) -> None:
    # In fixture Employment Rights Act 1996:
    # uk/ukpga/1996/18/s98/2 has children: a, b, ba, c, d
    base = "uk/ukpga/1996/18/s98/2/a"

    # Pattern: (a) to (d)
    res = expand_siblings("Quote section 98(2)(a) to (d) of the Act", base, fixture_text_store)
    assert res == [
        "uk/ukpga/1996/18/s98/2/a",
        "uk/ukpga/1996/18/s98/2/b",
        "uk/ukpga/1996/18/s98/2/ba",
        "uk/ukpga/1996/18/s98/2/c",
        "uk/ukpga/1996/18/s98/2/d",
    ]

    # Pattern: (a)-(d)
    res = expand_siblings("Quote section 98(2)(a)-(d)", base, fixture_text_store)
    assert len(res) == 5

    # Pattern: (a) - (d)
    res = expand_siblings("Quote section 98(2)(a) - (d)", base, fixture_text_store)
    assert len(res) == 5

    # Pattern: (a) and (b)
    res = expand_siblings("Quote section 98(2)(a) and (b)", base, fixture_text_store)
    assert res == [
        "uk/ukpga/1996/18/s98/2/a",
        "uk/ukpga/1996/18/s98/2/b",
    ]

    # Pattern: (a), (b) and (c)
    res = expand_siblings("Quote section 98(2)(a), (b) and (c)", base, fixture_text_store)
    assert res == [
        "uk/ukpga/1996/18/s98/2/a",
        "uk/ukpga/1996/18/s98/2/b",
        "uk/ukpga/1996/18/s98/2/ba",
        "uk/ukpga/1996/18/s98/2/c",
    ]

    # Pattern: (1) to (3) under s98 (includes s98/2A in store order between s98/2 and s98/3)
    base_s98_1 = "uk/ukpga/1996/18/s98/1"
    res = expand_siblings("Quote section 98(1) to (3)", base_s98_1, fixture_text_store)
    assert res == [
        "uk/ukpga/1996/18/s98/1",
        "uk/ukpga/1996/18/s98/2",
        "uk/ukpga/1996/18/s98/2A",
        "uk/ukpga/1996/18/s98/3",
    ]


def test_expand_siblings_unclear_cases(fixture_text_store: TextStore) -> None:
    base = "uk/ukpga/1996/18/s98/2/a"

    # Coordinate is an instrument (<= 4 parts): unchanged
    assert expand_siblings("range (a) to (d)", "uk/ukpga/1996/18", fixture_text_store) == [
        "uk/ukpga/1996/18"
    ]

    # No range in query: unchanged
    assert expand_siblings("What does s98(2)(a) say?", base, fixture_text_store) == [base]

    # End before start: (d) to (a)
    assert expand_siblings("s98(2)(d) to (a)", "uk/ukpga/1996/18/s98/2/d", fixture_text_store) == [
        "uk/ukpga/1996/18/s98/2/d"
    ]

    # Label not found / not siblings
    assert expand_siblings("s98(2)(a) to (z)", base, fixture_text_store) == [base]

    # Store missing parent: mock store raising KeyError
    bad_store = MagicMock()
    bad_store.get.side_effect = KeyError("missing")
    assert expand_siblings("s98(2)(a) to (d)", base, bad_store) == [base]


# ------------------------------------------------ 8. Pipeline Range Query Expands Route and Receipt


def test_pipeline_range_query_expands_route_and_receipt(
    fixture_router: Router,
    store: CountingStore,
) -> None:
    coord = RouterCoordinate.parse("uk/ukpga/1996/18/s98/1")
    mock_router = MagicMock()
    mock_router.route.return_value = RouteResult(
        status=RouteStatus.BOUNDED,
        next_action=NextAction.RETRIEVE_BOUNDED,
        coordinates=(coord,),
        candidates=(Candidate(coordinate=coord, label="s.98(1)"),),
    )
    mock_router.concepts = _get_concepts(fixture_router)
    mock_router._concepts = _get_concepts(fixture_router)

    rotation = FakeRotation([("Dismissal provisions quoted [P1].", "stop")])
    pipeline = Pipeline(
        router=mock_router,
        store=store,
        rotation=rotation,
        policy=POLICY,
    )

    query = "Quote section 98(1) to (3) of the Employment Rights Act 1996"
    events, _outcome = run(pipeline, query)

    # RouteEvent coordinates should be expanded to s98/1, s98/2, s98/2A, s98/3
    route_events = of(events, RouteEvent)
    assert len(route_events) == 1
    assert list(route_events[0].coordinates) == [
        "uk/ukpga/1996/18/s98/1",
        "uk/ukpga/1996/18/s98/2",
        "uk/ukpga/1996/18/s98/2A",
        "uk/ukpga/1996/18/s98/3",
    ]

    # ReceiptEvent fact coordinates should have all 4
    rec = receipt(events)
    assert rec.fact.coordinates == (
        "uk/ukpga/1996/18/s98/1",
        "uk/ukpga/1996/18/s98/2",
        "uk/ukpga/1996/18/s98/2A",
        "uk/ukpga/1996/18/s98/3",
    )

    # All coordinates read from store
    assert "uk/ukpga/1996/18/s98/1" in store.gets
    assert "uk/ukpga/1996/18/s98/2" in store.gets
    assert "uk/ukpga/1996/18/s98/2A" in store.gets
    assert "uk/ukpga/1996/18/s98/3" in store.gets


# ------------------------------------------------ 9. Layer 2: Cross-refs, Ordering, Untrimmed


def test_select_ranked_windows_promotes_targeted_xref_not_omnibus() -> None:
    query = "agree work more than 48 hours week"
    w_reg4 = _make_window(
        "uk/uksi/1998/1833/reg4/1",
        "A worker's working time shall not exceed 48 hours each week.",
        num=1,
    )
    w_reg5 = Window(
        passage_id="P2",
        coordinate="uk/uksi/1998/1833/reg5/2",
        heading="Regulation 5(2) (Agreement to exclude the maximum)",
        text="An agreement for the purposes of regulation 4 may apply indefinitely.",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-04-06",
        source_url="https://example.com/reg5/2",
    )
    w_omni = Window(
        passage_id="P3",
        coordinate="uk/uksi/1998/1833/reg18/2",
        heading="Regulation 18(2) (Excluded sectors)",
        text="Regulations 4(1), 6(1), 8, 10(1), 11(1), 12(1) and 13 do not apply.",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-04-06",
        source_url="https://example.com/reg18/2",
    )
    extra = [
        _make_window(f"uk/uksi/1998/1833/reg{i}/1", f"Other hours week text {i}.", num=i)
        for i in range(6, 14)
    ]
    all_windows = [w_reg4, w_reg5, w_omni, *extra]
    ranked = [
        ("uk/uksi/1998/1833/reg4", 0.9),
        *[(f"uk/uksi/1998/1833/reg{i}", 0.8 - i * 0.01) for i in range(6, 14)],
        ("uk/uksi/1998/1833/reg18", 0.2),
        ("uk/uksi/1998/1833/reg5", 0.1),
    ]

    sel = select_ranked_windows(all_windows, ranked, query, budget_tokens=1500, max_windows=8)
    coords = [w.coordinate for w in sel.windows]
    assert "uk/uksi/1998/1833/reg5/2" in coords
    assert "uk/uksi/1998/1833/reg18/2" not in coords


def test_select_ranked_windows_keeps_long_window_untrimmed_within_budget() -> None:
    query = "protected disclosure qualifying period"
    # > 600 chars so trim_window_text would chop the tail, yet fits inside budget=4000
    long_text = (
        "(3) Subsection (1) does not apply if— "
        + " ".join(f"({chr(97 + i % 26)}) section {98 + i} applies," for i in range(30))
        + " (ff) section 103A applies."
    )
    assert len(long_text) > 600
    w1 = _make_window("uk/ukpga/1996/18/s108/1", "Two years qualifying period.", num=1)
    w3 = _make_window("uk/ukpga/1996/18/s108/3", long_text, num=2)
    w_other = _make_window("uk/ukpga/1996/18/s103A", "Protected disclosure dismissal.", num=3)
    ranked = [
        ("uk/ukpga/1996/18/s103A", 0.95),
        ("uk/ukpga/1996/18/s108", 0.90),
    ]

    sel = select_ranked_windows(
        [w_other, w1, w3], ranked, query, budget_tokens=4000, max_windows=12
    )
    by_coord = {w.coordinate: w for w in sel.windows}
    assert by_coord["uk/ukpga/1996/18/s108/3"].highlight is None


def test_select_ranked_windows_depth_for_ranks_two_and_three_with_12_windows() -> None:
    query = "annual leave entitlement"
    w_s1 = [
        _make_window(f"uk/uksi/1998/1833/reg13/{i}", f"leave reg13 {i}", num=i) for i in range(1, 5)
    ]
    w_s2 = [
        _make_window(f"uk/uksi/1998/1833/reg13A/{i}", f"leave reg13A {i}", num=10 + i)
        for i in range(1, 5)
    ]
    w_s3 = [
        _make_window(f"uk/uksi/1998/1833/reg15B/{i}", f"leave reg15B {i}", num=20 + i)
        for i in range(1, 5)
    ]
    w_rest = [
        _make_window(f"uk/uksi/1998/1833/reg{20 + i}/1", f"leave reg{20 + i}", num=30 + i)
        for i in range(8)
    ]
    all_windows = [*w_s1, *w_s2, *w_s3, *w_rest]
    ranked = [
        ("uk/uksi/1998/1833/reg13", 1.0),
        ("uk/uksi/1998/1833/reg13A", 0.9),
        ("uk/uksi/1998/1833/reg15B", 0.8),
        *[(f"uk/uksi/1998/1833/reg{20 + i}", 0.5 - i * 0.01) for i in range(8)],
    ]

    sel = select_ranked_windows(all_windows, ranked, query, budget_tokens=4000, max_windows=12)
    assert len(sel.windows) == 12
    reg13a_count = sum(1 for w in sel.windows if "/reg13A/" in w.coordinate)
    reg15b_count = sum(1 for w in sel.windows if "/reg15B/" in w.coordinate)
    assert reg13a_count == 3
    assert reg15b_count == 3


def test_select_ranked_windows_keeps_huge_window_trimmed_above_untrimmed_max() -> None:
    query = "special qualifying exemption clause"
    huge_text = (
        ("Introductory filler words repeated. " * 110)
        + "special qualifying exemption clause applies here. "
        + ("Trailing schedule text repeated. " * 20)
    )
    assert len(huge_text) > UNTRIMMED_MAX_CHARS
    w_huge = _make_window("uk/ukpga/1996/18/s108/3", huge_text, num=1)
    w_other = _make_window("uk/ukpga/1996/18/s103A", "Protected disclosure.", num=2)
    w_extra = _make_window("uk/ukpga/1996/18/s109/1", "Other unrelated text.", num=3)
    ranked = [
        ("uk/ukpga/1996/18/s103A", 0.95),
        ("uk/ukpga/1996/18/s108", 0.90),
        ("uk/ukpga/1996/18/s109", 0.50),
    ]

    sel = select_ranked_windows(
        [w_other, w_huge, w_extra], ranked, query, budget_tokens=4000, max_windows=2
    )
    assert sel.strategy == "ranked"
    by_coord = {w.coordinate: w for w in sel.windows}
    assert by_coord["uk/ukpga/1996/18/s108/3"].highlight is not None


def test_select_ranked_windows_round4_distributes_round_robin() -> None:
    query = "annual leave entitlement"
    w_s1 = _make_window("uk/uksi/1998/1833/reg1/1", "annual leave reg1", num=1)
    w_s2 = [
        _make_window(f"uk/uksi/1998/1833/reg2/{i}", f"annual leave reg2 {i}", num=10 + i)
        for i in range(1, 6)
    ]
    w_s3 = [
        _make_window(f"uk/uksi/1998/1833/reg3/{i}", f"annual leave reg3 {i}", num=20 + i)
        for i in range(1, 6)
    ]
    w_s4 = [
        _make_window(f"uk/uksi/1998/1833/reg4/{i}", f"annual leave reg4 {i}", num=30 + i)
        for i in range(1, 6)
    ]
    w_rest = [
        _make_window(f"uk/uksi/1998/1833/reg{10 + i}/1", f"annual leave reg{10 + i}", num=40 + i)
        for i in range(3)
    ]
    all_windows = [w_s1, *w_s2, *w_s3, *w_s4, *w_rest]
    ranked = [
        ("uk/uksi/1998/1833/reg1", 1.0),
        ("uk/uksi/1998/1833/reg2", 0.9),
        ("uk/uksi/1998/1833/reg3", 0.8),
        ("uk/uksi/1998/1833/reg4", 0.7),
        *[(f"uk/uksi/1998/1833/reg{10 + i}", 0.5 - i * 0.01) for i in range(3)],
    ]

    sel = select_ranked_windows(all_windows, ranked, query, budget_tokens=4000, max_windows=12)
    assert len(sel.windows) == 12
    reg2_count = sum(1 for w in sel.windows if "/reg2/" in w.coordinate)
    reg3_count = sum(1 for w in sel.windows if "/reg3/" in w.coordinate)
    reg4_count = sum(1 for w in sel.windows if "/reg4/" in w.coordinate)
    assert reg2_count == TOP_SECTION_WINDOWS
    assert reg3_count == TOP_SECTION_WINDOWS
    assert reg4_count == 2


def test_premise_passage_trims_to_highlight_and_clears_limbs() -> None:
    long_text = ("A " * 500) + "target clause here." + (" B" * 500)
    passage = Passage(
        text=long_text,
        coordinate="uk/ukpga/2015/15/sch5",
        kind=PassageKind.PROVISION,
        heading="Schedule 5",
        limbs=("limb 1", "limb 2"),
    )
    win_untrimmed = _make_window("uk/ukpga/2015/15/sch5", long_text, num=1)
    assert _premise_passage(passage, win_untrimmed) is passage

    win_short_hl = Window(
        passage_id="P1",
        coordinate="uk/ukpga/2015/15/sch5",
        heading="Schedule 5",
        text="Short text.",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-04-06",
        source_url="https://example.com/sch5",
        highlight=(0, 5),
    )
    short_passage = Passage(
        text="Short text.",
        coordinate="uk/ukpga/2015/15/sch5",
        kind=PassageKind.PROVISION,
        limbs=("limb",),
    )
    assert _premise_passage(short_passage, win_short_hl) is short_passage

    win_trimmed = Window(
        passage_id="P1",
        coordinate="uk/ukpga/2015/15/sch5",
        heading="Schedule 5",
        text=long_text,
        status=TemporalStatus.IN_FORCE,
        version_date="2026-04-06",
        source_url="https://example.com/sch5",
        highlight=(1000, 1019),
    )
    trimmed = _premise_passage(passage, win_trimmed)
    assert trimmed is not passage
    assert len(trimmed.text) < len(long_text)
    assert "target clause here." in trimmed.text
    assert trimmed.limbs == ()


# ------------------------------------------------ 10. Structural Extent, Exception Xrefs, Clauses


def test_split_subqueries_compound_and_single_cases() -> None:
    assert split_subqueries("") == []
    assert split_subqueries("What is s. 2 of the Health and Safety at Work etc. Act 1974?") == [
        "What is s. 2 of the Health and Safety at Work etc. Act 1974?"
    ]
    assert split_subqueries(
        "Under s.9 of the Consumer Rights Act 2015, what must goods be? (Consumer Rights Act 2015)"
    ) == [
        "Under s.9 of the Consumer Rights Act 2015, what must goods be? (Consumer Rights Act 2015)"
    ]
    assert split_subqueries("Does this apply in England and Wales?") == [
        "Does this apply in England and Wales?"
    ]
    assert split_subqueries(
        "What is the standard statutory time limit for bringing a simple breach of contract "
        "claim in the UK, and does the Limitation Act 1980 govern claims across all UK nations?"
    ) == [
        (
            "What is the standard statutory time limit for bringing a simple breach of contract "
            "claim in the UK"
        ),
        "does the Limitation Act 1980 govern claims across all UK nations?",
    ]
    assert split_subqueries(
        "Under the Unfair Contract Terms Act 1977, can a commercial supplier exclude liability "
        "for negligence in a standard written B2B contract? Identify the key statutory exceptions "
        "where these controls do not apply."
    ) == [
        (
            "Under the Unfair Contract Terms Act 1977, can a commercial supplier exclude liability "
            "for negligence in a standard written B2B contract?"
        ),
        "Identify the key statutory exceptions where these controls do not apply.",
    ]


def test_rank_sections_compound_query_interleaves_secondary_clause(
    fixture_router: Router,
) -> None:
    concepts = _get_concepts(fixture_router)
    ranges = build_instrument_ranges(concepts)
    start_doc, end_doc = ranges["uk/ukpga/1996/18"]
    num_provisions = end_doc - start_doc

    # Find doc offsets for s124 (clause 1 target) and s98 (clause 2 target).
    era_coords = [concepts.doc(d).coordinate for d in range(start_doc, end_doc)]
    s124_off = next(i for i, c in enumerate(era_coords) if c.endswith("/s124"))
    s98_off = next(i for i, c in enumerate(era_coords) if c.endswith("/s98"))

    def _fake_embed(text: str) -> np.ndarray:
        vec = np.zeros(2, dtype=np.float32)
        if "dismissal" in text.lower():
            vec[1] = 1.0
        else:
            vec[0] = 1.0
        return vec

    def _fake_score(q_vec: np.ndarray, start: int, end: int) -> np.ndarray:
        del start, end
        scores = np.zeros(num_provisions, dtype=np.float32)
        if q_vec[1] > 0.5:
            scores[s98_off] = 10.0
        else:
            scores[s124_off] = 10.0
        return scores

    mock_store = MagicMock()
    mock_store.score_rows.side_effect = _fake_score
    mock_embedder = MagicMock()
    mock_embedder.embed_query.side_effect = _fake_embed
    mock_dense = MagicMock()
    mock_dense.store = mock_store
    mock_dense.embedder = mock_embedder

    results = rank_sections(
        "What is the compensatory award cap? And when is dismissal fair?",
        "uk/ukpga/1996/18",
        concepts=concepts,
        ranges=ranges,
        dense=mock_dense,
    )
    assert mock_embedder.embed_query.call_count == 3
    scores = [score for _, score in results]
    assert scores == sorted(scores, reverse=True)
    top6 = [coord for coord, _ in results[:6]]
    assert "uk/ukpga/1996/18/s124" in top6
    assert "uk/ukpga/1996/18/s98" in top6


def test_select_ranked_windows_reserves_extent_window_on_territorial_cue() -> None:
    w_s5 = Window(
        passage_id="P1",
        coordinate="uk/ukpga/1980/58/s5",
        heading="Limitation Act 1980, section 5 (Simple contract)",
        text="An action founded on simple contract shall not be brought after six years.",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/s5",
    )
    extra = [
        _make_window(
            f"uk/ukpga/1980/58/s{10 + i}",
            f"Contract claim limit detail {10 + i}.",
            num=2 + i,
        )
        for i in range(9)
    ]
    w_s41_1 = Window(
        passage_id="P11",
        coordinate="uk/ukpga/1980/58/s41/1",
        heading="Limitation Act 1980, section 41(1) (Short title, commencement and extent)",
        text="(1) This Act may be cited as the Limitation Act 1980.",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/s41/1",
    )
    w_s41_3 = Window(
        passage_id="P12",
        coordinate="uk/ukpga/1980/58/s41/3",
        heading="Limitation Act 1980, section 41(3) (Short title, commencement and extent)",
        text="(3) Section 35 comes into force to the extent set out in the order.",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/s41/3",
    )
    w_s41_4 = Window(
        passage_id="P13",
        coordinate="uk/ukpga/1980/58/s41/4",
        heading="Limitation Act 1980, section 41(4) (Short title, commencement and extent)",
        text=(
            "(4) Section 14(1) shall extend to Northern Ireland, but otherwise this Act "
            "does not extend to Scotland or to Northern Ireland."
        ),
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/s41/4",
    )
    all_windows = [w_s5, *extra, w_s41_1, w_s41_3, w_s41_4]
    ranked = [
        ("uk/ukpga/1980/58/s5", 0.9),
        *[(f"uk/ukpga/1980/58/s{10 + i}", 0.8 - i * 0.01) for i in range(9)],
    ]

    # Territorial cue reserves the territorial extent subsection s41/4 even if unranked.
    sel_uk = select_ranked_windows(
        all_windows,
        ranked,
        "What is the contract claim time limit in the UK, and does it cover all UK nations?",
        budget_tokens=1500,
        max_windows=8,
    )
    uk_coords = [w.coordinate for w in sel_uk.windows]
    assert "uk/ukpga/1980/58/s5" in uk_coords
    assert "uk/ukpga/1980/58/s41/4" in uk_coords
    assert "uk/ukpga/1980/58/s41/1" not in uk_coords

    # Without territorial cues, s41 is not reserved.
    sel_plain = select_ranked_windows(
        all_windows,
        ranked,
        "What is the simple contract claim time limit?",
        budget_tokens=1500,
        max_windows=8,
    )
    assert all("/s41" not in w.coordinate for w in sel_plain.windows)


def test_select_ranked_windows_reserves_two_extent_windows_when_multiple_territorial() -> None:
    extra = [
        _make_window(f"uk/ukpga/1977/50/s{i}", f"Contract clause {i}.", num=i) for i in range(1, 10)
    ]
    w_s32_1 = Window(
        passage_id="P10",
        coordinate="uk/ukpga/1977/50/s32/1",
        heading="Unfair Contract Terms Act 1977, section 32(1) (Citation and extent)",
        text="(1) This Act may be cited as the Unfair Contract Terms Act 1977.",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/s32/1",
    )
    w_s32_2 = Window(
        passage_id="P11",
        coordinate="uk/ukpga/1977/50/s32/2",
        heading="Unfair Contract Terms Act 1977, section 32(2) (Citation and extent)",
        text="(2) Part I extends to England and Wales and Northern Ireland, not Scotland.",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/s32/2",
    )
    w_s32_3 = Window(
        passage_id="P12",
        coordinate="uk/ukpga/1977/50/s32/3",
        heading="Unfair Contract Terms Act 1977, section 32(3) (Citation and extent)",
        text="(3) Part II extends to Scotland only.",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/s32/3",
    )
    ranked = [(f"uk/ukpga/1977/50/s{i}", 0.9 - i * 0.01) for i in range(1, 10)]
    sel = select_ranked_windows(
        [*extra, w_s32_1, w_s32_2, w_s32_3],
        ranked,
        "Does this Act extend across Scotland and England and Wales?",
        budget_tokens=1500,
        max_windows=8,
    )
    coords = {w.coordinate for w in sel.windows}
    assert "uk/ukpga/1977/50/s32/2" in coords
    assert "uk/ukpga/1977/50/s32/3" in coords
    assert "uk/ukpga/1977/50/s32/1" not in coords


def test_select_ranked_windows_relaxes_exception_xrefs_and_follows_forward_schedule() -> None:
    w_s2 = Window(
        passage_id="P1",
        coordinate="uk/ukpga/1977/50/s2/1",
        heading="Unfair Contract Terms Act 1977, section 2(1) (Negligence liability)",
        text="(1) A person cannot exclude liability for death resulting from negligence.",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/s2/1",
    )
    w_s3 = Window(
        passage_id="P2",
        coordinate="uk/ukpga/1977/50/s3/1",
        heading="Unfair Contract Terms Act 1977, section 3(1) (Liability arising in contract)",
        text="(1) Applies to standard written business contracts.",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/s3/1",
    )
    # Cites 4 distinct sections (> 2) and forwards to Schedule 1.
    w_s1 = Window(
        passage_id="P3",
        coordinate="uk/ukpga/1977/50/s1/2",
        heading="Unfair Contract Terms Act 1977, section 1(2) (Scope of Part I)",
        text=(
            "(2) The operation of sections 2, 3 and 7 is subject to the exceptions "
            "made by Schedule 1."
        ),
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/s1/2",
    )
    # Cites 4 distinct sections (> 2) and contains exception phrase.
    w_s27 = Window(
        passage_id="P4",
        coordinate="uk/ukpga/1977/50/s27/1",
        heading="Unfair Contract Terms Act 1977, section 27(1) (Choice of law clauses)",
        text=(
            "(1) Where English law applies only by choice, sections 2, 7, 16 and 21 do not operate."
        ),
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/s27/1",
    )
    w_sch1_stub = Window(
        passage_id="P5",
        coordinate="uk/ukpga/1977/50/sch1",
        heading="Unfair Contract Terms Act 1977, Schedule 1 (Scope of Sections 2, 3 and 7)",
        text="Section 1(2).",
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/sch1",
    )
    w_sch1_p1 = Window(
        passage_id="P6",
        coordinate="uk/ukpga/1977/50/sch1/para1",
        heading="Unfair Contract Terms Act 1977, Schedule 1(para1) (Scope of Sections 2, 3 and 7)",
        text=(
            "(1) Sections 2 and 3 of this Act do not extend to any contract of insurance "
            "or interest in land."
        ),
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/sch1/para1",
    )
    w_sch4_repeal = Window(
        passage_id="P7",
        coordinate="uk/ukpga/1977/50/sch4",
        heading="Unfair Contract Terms Act 1977, Schedule 4 (Repeals)",
        text=(
            "Repeals of sections 1, 2, 3, 5, 6, 7, 12, 13, 15, 31, 43, 55 and 61 "
            "are subject to savings."
        ),
        status=TemporalStatus.IN_FORCE,
        version_date="2026-07-29",
        source_url="https://example.com/sch4",
    )
    fillers = [
        _make_window(f"uk/ukpga/1977/50/s{i}/1", f"Other contract negligence text {i}.", num=10 + i)
        for i in range(4, 10)
    ]
    all_windows = [w_s1, w_s2, w_s3, *fillers, w_s27, w_sch1_stub, w_sch1_p1, w_sch4_repeal]
    ranked = [
        ("uk/ukpga/1977/50/s2", 0.95),
        ("uk/ukpga/1977/50/s3", 0.90),
        *[(f"uk/ukpga/1977/50/s{i}", 0.80 - i * 0.01) for i in range(4, 10)],
        ("uk/ukpga/1977/50/s1", 0.30),
        ("uk/ukpga/1977/50/s27", 0.25),
        ("uk/ukpga/1977/50/sch4", 0.20),
    ]

    sel = select_ranked_windows(
        all_windows,
        ranked,
        "Can a supplier exclude negligence? Identify exceptions where controls do not apply.",
        budget_tokens=4000,
        max_windows=8,
    )
    coords = {w.coordinate for w in sel.windows}
    assert "uk/ukpga/1977/50/s2/1" in coords
    assert "uk/ukpga/1977/50/s3/1" in coords
    assert "uk/ukpga/1977/50/s1/2" in coords
    assert "uk/ukpga/1977/50/s27/1" in coords
    assert "uk/ukpga/1977/50/sch1/para1" in coords
    assert "uk/ukpga/1977/50/sch1" not in coords
    assert "uk/ukpga/1977/50/sch4" not in coords


@pytest.mark.data
def test_real_corpus_whole_act_extent_and_ucta_exceptions(real_data_root: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    store_dir = repo_root / "artefacts" / "store"
    dense_dir = repo_root / "artefacts" / "dense" / "index"
    models_dir = repo_root / "artefacts" / "models"
    if not (store_dir.is_dir() and dense_dir.is_dir() and models_dir.is_dir()):
        pytest.skip("requires built artefacts/store, artefacts/dense/index, and artefacts/models")

    router = Router.from_path(real_data_root / "index", concepts=real_data_root / "concepts")
    concepts = _get_concepts(router)
    ranges = build_instrument_ranges(concepts)
    store = open_store(store_dir)
    dense_store = BinaryInt8Store.open(dense_dir, corpus_id=store.corpus_id)
    embedder = load_model("bge-small-en-v1.5", str(models_dir))
    dense = DenseRetriever(embedder, dense_store, concepts)

    q1 = (
        "What is the standard statutory time limit for bringing a simple breach of contract claim "
        "in the UK, and does the Limitation Act 1980 govern claims across all UK nations?"
    )
    lim_rows = store.get("uk/ukpga/1980/58")
    lim_windows = build_windows(Premise.from_records(lim_rows), lim_rows)
    lim_ranked = rank_sections(
        q1, "uk/ukpga/1980/58", concepts=concepts, ranges=ranges, dense=dense
    )
    for budget, mw in ((1500, 8), (4000, 12)):
        lim_sel = select_ranked_windows(
            lim_windows, lim_ranked, q1, budget_tokens=budget, max_windows=mw
        )
        lim_coords = {w.coordinate for w in lim_sel.windows}
        assert "uk/ukpga/1980/58/s5" in lim_coords
        assert "uk/ukpga/1980/58/s41/4" in lim_coords

    q2 = (
        "Under the Unfair Contract Terms Act 1977, can a commercial supplier exclude liability for "
        "negligence in a standard written B2B contract? Identify the key statutory exceptions "
        "where these controls do not apply."
    )
    ucta_rows = store.get("uk/ukpga/1977/50")
    ucta_windows = build_windows(Premise.from_records(ucta_rows), ucta_rows)
    ucta_ranked = rank_sections(
        q2, "uk/ukpga/1977/50", concepts=concepts, ranges=ranges, dense=dense
    )
    ucta_sel_8 = select_ranked_windows(
        ucta_windows, ucta_ranked, q2, budget_tokens=1500, max_windows=8
    )
    ucta_coords_8 = {w.coordinate for w in ucta_sel_8.windows}
    assert "uk/ukpga/1977/50/s2/1" in ucta_coords_8
    assert any(c.startswith("uk/ukpga/1977/50/s26/") for c in ucta_coords_8)
    assert any(c.startswith("uk/ukpga/1977/50/s27/") for c in ucta_coords_8)
    assert any(c.startswith("uk/ukpga/1977/50/sch1/") for c in ucta_coords_8)
    assert any(c.startswith("uk/ukpga/1977/50/s1/") for c in ucta_coords_8)

    ucta_sel = select_ranked_windows(
        ucta_windows, ucta_ranked, q2, budget_tokens=4000, max_windows=12
    )
    ucta_coords = {w.coordinate for w in ucta_sel.windows}
    assert {
        "uk/ukpga/1977/50/s2/1",
        "uk/ukpga/1977/50/s2/2",
        "uk/ukpga/1977/50/s2/3",
    } <= ucta_coords
    assert any(c.startswith("uk/ukpga/1977/50/s26/") for c in ucta_coords)
    assert any(c.startswith("uk/ukpga/1977/50/s27/") for c in ucta_coords)
    assert any(c.startswith("uk/ukpga/1977/50/sch1/") for c in ucta_coords)
    assert any(c.startswith("uk/ukpga/1977/50/s1/") for c in ucta_coords)


def _heading_window(
    coord: str,
    heading: str,
    text: str,
    num: int = 1,
    status: TemporalStatus = TemporalStatus.IN_FORCE,
) -> Window:
    return Window(
        passage_id=f"P{num}",
        coordinate=coord,
        heading=heading,
        text=text,
        status=status,
        version_date="2026-07-29",
        source_url=f"https://example.com/{coord}",
    )


def test_select_ranked_windows_demotes_non_operative_and_ignores_external_xrefs() -> None:
    query = "How long do I have to sue in tort?"
    w_s2 = _heading_window(
        "uk/ukpga/1980/58/s2",
        "Limitation Act 1980, section 2 (Time limit for actions founded on tort)",
        "An action founded on tort shall not be brought after six years.",
        num=1,
    )
    w_ext_cite = _heading_window(
        "uk/ukpga/1980/58/s11B/2",
        "Limitation Act 1980, section 11B(2) (Actions against insurers etc)",
        (
            "(2) An action under section 2 of the Automated and Electric Vehicles Act 2018 "
            "may not be brought after long delay in tort."
        ),
        num=2,
    )
    w_belong = _heading_window(
        "uk/ukpga/1980/58/s27A/5",
        "Limitation Act 1980, section 27A(5) (Proceeds of crime)",
        "(5) Property belonging to another under section 3(2) of this Act.",
        num=3,
    )
    w_s3 = _heading_window(
        "uk/ukpga/1980/58/s3/1",
        "Limitation Act 1980, section 3(1) (Successive conversions)",
        "(1) Further conversion of a chattel: six years.",
        num=4,
    )
    w_sch3 = _heading_window(
        "uk/ukpga/1980/58/sch3/para8",
        "Limitation Act 1980, Schedule 3(para8) (Consequential Amendments)",
        "Consequential amendment on tort.",
        num=5,
    )
    fillers = [
        _heading_window(
            f"uk/ukpga/1980/58/s{50 + i}/1",
            f"Limitation Act 1980, section {50 + i}(1) (Other tort rule {i})",
            f"Other tort provision {i}.",
            num=10 + i,
        )
        for i in range(6)
    ]
    all_windows = [w_s2, w_s3, w_ext_cite, w_belong, w_sch3, *fillers]
    ranked = [
        ("uk/ukpga/1980/58/s2", 0.95),
        ("uk/ukpga/1980/58/s3", 0.90),
        ("uk/ukpga/1980/58/sch3/para8", 0.85),
        *[(f"uk/ukpga/1980/58/s{50 + i}", 0.70 - i * 0.01) for i in range(6)],
        ("uk/ukpga/1980/58/s11B", 0.20),
        ("uk/ukpga/1980/58/s27A", 0.10),
    ]

    sel = select_ranked_windows(all_windows, ranked, query, budget_tokens=1500, max_windows=8)
    coords = [w.coordinate for w in sel.windows]
    assert "uk/ukpga/1980/58/s2" in coords
    assert "uk/ukpga/1980/58/sch3/para8" not in coords
    assert "uk/ukpga/1980/58/s11B/2" not in coords
    assert "uk/ukpga/1980/58/s27A/5" not in coords

    sel_conseq = select_ranked_windows(
        all_windows,
        ranked,
        "What consequential amendments are in Schedule 3?",
        budget_tokens=1500,
        max_windows=8,
    )
    assert any(w.coordinate == "uk/ukpga/1980/58/sch3/para8" for w in sel_conseq.windows)


def test_select_ranked_windows_pairs_scope_subsection_and_broad_qualifiers() -> None:
    query = "How long do I have to sue in tort?"
    w_s2 = _heading_window(
        "uk/ukpga/1980/58/s2",
        "Limitation Act 1980, section 2 (Time limit for actions founded on tort)",
        "An action founded on tort shall not be brought after six years.",
        num=1,
    )
    w_s3 = _heading_window(
        "uk/ukpga/1980/58/s3/1",
        "Limitation Act 1980, section 3(1) (Successive conversions)",
        "(1) Six years from original conversion.",
        num=2,
    )
    w_s4a = _heading_window(
        "uk/ukpga/1980/58/s4A",
        "Limitation Act 1980, section 4A (Time limit for actions for defamation)",
        "The time limit under section 2 of this Act shall not apply; one year.",
        num=3,
    )
    # Blanket override with scope-only (1) -> (3) referencing subsection (4)
    w_s11_1 = _heading_window(
        "uk/ukpga/1980/58/s11/1",
        "Limitation Act 1980, section 11(1) (Special time limit for personal injuries)",
        "(1) This section applies to any action for damages for negligence or nuisance.",
        num=4,
    )
    w_s11_2 = _heading_window(
        "uk/ukpga/1980/58/s11/2",
        "Limitation Act 1980, section 11(2) (Special time limit for personal injuries)",
        "(2) None of the time limits given in the preceding provisions of this Act shall apply.",
        num=5,
    )
    w_s11_3 = _heading_window(
        "uk/ukpga/1980/58/s11/3",
        "Limitation Act 1980, section 11(3) (Special time limit for personal injuries)",
        "(3) An action shall not be brought after the period applicable in subsection (4) below.",
        num=6,
    )
    w_s11_4 = _heading_window(
        "uk/ukpga/1980/58/s11/4",
        "Limitation Act 1980, section 11(4) (Special time limit for personal injuries)",
        "(4) The period applicable is three years from accrual or date of knowledge.",
        num=7,
    )
    # Direct override with scope-only (1) and a definition (10) containing "long"
    w_s14a_1 = _heading_window(
        "uk/ukpga/1980/58/s14A/1",
        "Limitation Act 1980, section 14A(1) (Special time limit for negligence actions)",
        "(1) This section applies to any action for damages for negligence.",
        num=8,
    )
    w_s14a_2 = _heading_window(
        "uk/ukpga/1980/58/s14A/2",
        "Limitation Act 1980, section 14A(2) (Special time limit for negligence actions)",
        "(2) Section 2 of this Act shall not apply to an action to which this section applies.",
        num=9,
    )
    w_s14a_4 = _heading_window(
        "uk/ukpga/1980/58/s14A/4",
        "Limitation Act 1980, section 14A(4) (Special time limit for negligence actions)",
        "(4) That period is six years from accrual or three years from starting date.",
        num=10,
    )
    w_s14a_10 = _heading_window(
        "uk/ukpga/1980/58/s14A/10",
        "Limitation Act 1980, section 14A(10) (Special time limit for negligence actions)",
        "(10) Knowledge includes facts ascertainable so long as reasonable.",
        num=11,
    )
    # Direct operative subsection without relative ref (s11A/1 + s11A/3)
    w_s11a_1 = _heading_window(
        "uk/ukpga/1980/58/s11A/1",
        "Limitation Act 1980, section 11A(1) (Defective products)",
        "(1) This section shall apply to an action under the Consumer Protection Act 1987.",
        num=12,
    )
    w_s11a_3 = _heading_window(
        "uk/ukpga/1980/58/s11A/3",
        "Limitation Act 1980, section 11A(3) (Defective products)",
        "(3) An action shall not be brought after the expiration of ten years.",
        num=13,
    )
    w_s14b = _heading_window(
        "uk/ukpga/1980/58/s14B/1",
        "Limitation Act 1980, section 14B(1) (Overriding time limit for negligence)",
        "(1) Fifteen years overriding longstop from act or omission.",
        num=14,
    )
    w_s28 = _heading_window(
        "uk/ukpga/1980/58/s28/1",
        "Limitation Act 1980, section 28(1) (Extension of limitation period in case of disability)",
        "(1) Six years from when person ceased to be under a disability.",
        num=15,
    )
    w_s32 = _heading_window(
        "uk/ukpga/1980/58/s32/1",
        "Limitation Act 1980, section 32(1) (Postponement of limitation period in case of fraud)",
        "(1) Period shall not begin to run until fraud, concealment or mistake discovered.",
        num=16,
    )
    w_s41 = _heading_window(
        "uk/ukpga/1980/58/s41/4",
        "Limitation Act 1980, section 41(4) (Short title, commencement and extent)",
        "(4) Otherwise this Act does not extend to Scotland or to Northern Ireland.",
        num=17,
    )
    fillers = [
        _heading_window(
            f"uk/ukpga/1980/58/s{20 + i}/1",
            f"Limitation Act 1980, section {20 + i}(1) (Other action)",
            f"Other limitation rule {i}.",
            num=20 + i,
        )
        for i in range(4)
    ]
    all_windows = [
        w_s2,
        w_s3,
        w_s4a,
        w_s11_1,
        w_s11_2,
        w_s11_3,
        w_s11_4,
        w_s11a_1,
        w_s11a_3,
        w_s14a_1,
        w_s14a_2,
        w_s14a_4,
        w_s14a_10,
        w_s14b,
        w_s28,
        w_s32,
        w_s41,
        *fillers,
    ]
    ranked = [
        ("uk/ukpga/1980/58/s2", 0.99),
        ("uk/ukpga/1980/58/s3", 0.95),
        ("uk/ukpga/1980/58/s4A", 0.90),
        ("uk/ukpga/1980/58/s11A", 0.85),
        *[(f"uk/ukpga/1980/58/s{20 + i}", 0.70 - i * 0.01) for i in range(4)],
        ("uk/ukpga/1980/58/s11", 0.40),
        ("uk/ukpga/1980/58/s14A", 0.35),
        ("uk/ukpga/1980/58/s14B", 0.30),
        ("uk/ukpga/1980/58/s28", 0.25),
        ("uk/ukpga/1980/58/s32", 0.20),
        ("uk/ukpga/1980/58/s41", 0.10),
    ]

    sel_12 = select_ranked_windows(all_windows, ranked, query, budget_tokens=4000, max_windows=12)
    coords_12 = {w.coordinate for w in sel_12.windows}
    assert {
        "uk/ukpga/1980/58/s2",
        "uk/ukpga/1980/58/s4A",
        "uk/ukpga/1980/58/s11/1",
        "uk/ukpga/1980/58/s11/4",
        "uk/ukpga/1980/58/s14A/1",
        "uk/ukpga/1980/58/s14A/4",
        "uk/ukpga/1980/58/s14B/1",
        "uk/ukpga/1980/58/s28/1",
        "uk/ukpga/1980/58/s32/1",
        "uk/ukpga/1980/58/s41/4",
    } <= coords_12
    assert "uk/ukpga/1980/58/s14A/10" not in coords_12

    # At max_windows=8, implicit extent and broad qualifiers stay off.
    sel_8 = select_ranked_windows(all_windows, ranked, query, budget_tokens=1500, max_windows=8)
    coords_8 = {w.coordinate for w in sel_8.windows}
    assert "uk/ukpga/1980/58/s41/4" not in coords_8
    assert "uk/ukpga/1980/58/s32/1" not in coords_8


@pytest.mark.data
def test_real_corpus_tort_broad_multi_provision_selection(real_data_root: Path) -> None:
    from chapterverse.audit.policy import build_policy  # noqa: PLC0415
    from chapterverse.pipeline import AskRequest, PipelineConfig  # noqa: PLC0415
    from chapterverse.providers.presets import JUDGE_PRESET_NAME  # noqa: PLC0415

    repo_root = Path(__file__).resolve().parent.parent
    store_dir = repo_root / "artefacts" / "store"
    dense_dir = repo_root / "artefacts" / "dense" / "index"
    models_dir = repo_root / "artefacts" / "models"
    if not (store_dir.is_dir() and dense_dir.is_dir() and models_dir.is_dir()):
        pytest.skip("requires built artefacts/store, artefacts/dense/index, and artefacts/models")

    router = Router.from_path(real_data_root / "index", concepts=real_data_root / "concepts")
    concepts = _get_concepts(router)
    ranges = InstrumentRanges()
    ranges.start_background_build(concepts)
    assert ranges.wait(timeout=30)
    store = open_store(store_dir)
    dense_store = BinaryInt8Store.open(dense_dir, corpus_id=store.corpus_id)
    embedder = load_model("bge-small-en-v1.5", str(models_dir))
    dense = DenseRetriever(embedder, dense_store, concepts)

    pipeline = Pipeline(
        router=router,
        store=store,
        rotation=FakeRotation(names=()),
        policy=build_policy(JUDGE_PRESET_NAME),
        config=PipelineConfig(premise_budget_tokens=4000, max_prompt_windows=12),
        dense=dense,
        bound_ranker=ranges,
    )
    events: list[Any] = []
    pipeline.run(
        AskRequest(
            query="How long do I have to sue in tort? (s.2 Limitation Act 1980)",
            selected_coordinate="uk/ukpga/1980/58/s2",
        ),
        events.append,
    )

    route = next(e for e in events if isinstance(e, RouteEvent))
    sources = next(e for e in events if isinstance(e, SourcesEvent))
    assert route.coordinates == ("uk/ukpga/1980/58",)
    coords = {w.coordinate for w in sources.windows}
    assert {
        "uk/ukpga/1980/58/s2",
        "uk/ukpga/1980/58/s4A",
        "uk/ukpga/1980/58/s11/1",
        "uk/ukpga/1980/58/s11/4",
        "uk/ukpga/1980/58/s14A/1",
        "uk/ukpga/1980/58/s14A/4",
        "uk/ukpga/1980/58/s14B/1",
        "uk/ukpga/1980/58/s28/1",
        "uk/ukpga/1980/58/s32/1",
        "uk/ukpga/1980/58/s41/4",
    } <= coords
    assert not any("/sch3/" in c for c in coords)


def test_order_section_windows_prefers_operative_sub1_when_heading_covers_terms() -> None:
    from chapterverse.extractive import query_terms  # noqa: PLC0415
    from chapterverse.pipeline import _order_section_windows  # noqa: PLC0415

    w_sub1 = _heading_window(
        "uk/uksi/1998/1833/reg13A/1",
        "The Working Time Regulations 1998, regulation 13A(1) (Additional annual leave)",
        (
            "(1) Subject to regulation 26A and paragraphs (3) and (5), a worker is entitled "
            "in each leave year to a period of additional leave determined in accordance "
            "with paragraph (2)."
        ),
        num=1,
    )
    w_sub2 = _heading_window(
        "uk/uksi/1998/1833/reg13A/2",
        "The Working Time Regulations 1998, regulation 13A(2) (Additional annual leave)",
        "(2) The period of additional leave is 1.6 weeks.",
        num=2,
    )
    w_sub7a = _heading_window(
        "uk/uksi/1998/1833/reg13A/7A",
        "The Working Time Regulations 1998, regulation 13A(7A) (Additional annual leave)",
        (
            "(7A) Where, as a result of taking a period of statutory leave in any leave year, "
            "a worker is unable to take some or all of the annual leave to which the worker "
            "is entitled in that leave year under this regulation, the worker is entitled "
            "to carry forward such untaken leave into the following leave year."
        ),
        num=3,
    )
    sec_windows = [(0, w_sub1), (1, w_sub2), (2, w_sub7a)]

    general_q = (
        "Under the Working Time Regulations 1998, how much annual leave is a worker entitled to?"
    )
    ordered_general = _order_section_windows(
        sec_windows, query_terms(general_q), sec_coord="uk/uksi/1998/1833/reg13A"
    )
    assert [w.coordinate for _, w, _ in ordered_general[:2]] == [
        "uk/uksi/1998/1833/reg13A/1",
        "uk/uksi/1998/1833/reg13A/2",
    ]

    carry_q = "Can a worker carry forward untaken leave under regulation 13A?"
    ordered_carry = _order_section_windows(
        sec_windows, query_terms(carry_q), sec_coord="uk/uksi/1998/1833/reg13A"
    )
    assert ordered_carry[0][1].coordinate == "uk/uksi/1998/1833/reg13A/7A"


def test_select_ranked_windows_skips_extension_qualifier_on_non_limitation_query() -> None:
    w_reg13_1 = _heading_window(
        "uk/uksi/1998/1833/reg13/1",
        "The Working Time Regulations 1998, regulation 13(1) (Entitlement to annual leave)",
        "(1) Subject to paragraph (5), a worker is entitled to four weeks' annual leave.",
        num=1,
    )
    w_reg13_5 = _heading_window(
        "uk/uksi/1998/1833/reg13/5",
        "The Working Time Regulations 1998, regulation 13(5) (Entitlement to annual leave)",
        "(5) Proportion of leave in first leave year.",
        num=2,
    )
    w_reg15d_1 = _heading_window(
        "uk/uksi/1998/1833/reg15D/1",
        "The Working Time Regulations 1998, regulation 15D(1) (Irregular hours workers)",
        "(1) Leave under regulation 15B may be taken in instalments.",
        num=3,
    )
    w_reg13a_1 = _heading_window(
        "uk/uksi/1998/1833/reg13A/1",
        "The Working Time Regulations 1998, regulation 13A(1) (Additional annual leave)",
        (
            "(1) Subject to paragraph (3), a worker is entitled to additional leave "
            "under paragraph (2)."
        ),
        num=4,
    )
    w_reg13a_2 = _heading_window(
        "uk/uksi/1998/1833/reg13A/2",
        "The Working Time Regulations 1998, regulation 13A(2) (Additional annual leave)",
        "(2) The period of additional leave is 1.6 weeks.",
        num=5,
    )
    w_reg13a_7a = _heading_window(
        "uk/uksi/1998/1833/reg13A/7A",
        "The Working Time Regulations 1998, regulation 13A(7A) (Additional annual leave)",
        "(7A) Worker entitled to carry forward untaken annual leave into following leave year.",
        num=6,
    )
    fillers = [
        _heading_window(
            f"uk/uksi/1998/1833/reg{20 + i}/1",
            f"The Working Time Regulations 1998, regulation {20 + i}(1) (Other leave rule)",
            f"Other working time rule {i}.",
            num=10 + i,
        )
        for i in range(6)
    ]
    w_reg30b = _heading_window(
        "uk/uksi/1998/1833/reg30B/2",
        (
            "The Working Time Regulations 1998, regulation 30B(2) "
            "(Extension of time limits to facilitate conciliation "
            "before institution of proceedings)"
        ),
        "(2) In working out when the time limit expires the conciliation period is not counted.",
        num=20,
    )
    all_windows = [
        w_reg13_1,
        w_reg13_5,
        w_reg15d_1,
        w_reg13a_1,
        w_reg13a_2,
        w_reg13a_7a,
        *fillers,
        w_reg30b,
    ]
    ranked = [
        ("uk/uksi/1998/1833/reg13", 0.99),
        ("uk/uksi/1998/1833/reg15D", 0.95),
        ("uk/uksi/1998/1833/reg13A", 0.90),
        *[(f"uk/uksi/1998/1833/reg{20 + i}", 0.70 - i * 0.01) for i in range(6)],
        ("uk/uksi/1998/1833/reg30B", 0.10),
    ]
    query = (
        "Under the Working Time Regulations 1998, how much annual leave is a worker entitled to?"
    )
    sel = select_ranked_windows(all_windows, ranked, query, budget_tokens=4000, max_windows=12)
    coords = {w.coordinate for w in sel.windows}
    assert "uk/uksi/1998/1833/reg13A/1" in coords
    assert "uk/uksi/1998/1833/reg13A/2" in coords
    assert "uk/uksi/1998/1833/reg30B/2" not in coords
