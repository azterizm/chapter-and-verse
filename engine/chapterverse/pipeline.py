"""The per-request read path (plan section 5): route, read, status, premise, generate and audit,
cite, receipt, as one ordered event stream (docs/ARCHITECTURE.md sections 3, 5 and 10).

:meth:`Pipeline.run` is synchronous and runs in one worker thread per request (ARCHITECTURE
section 6). It hands each event to ``emit`` as soon as it is decided; the app turns them into
SSE. Every stream it produces satisfies ``contracts.validate_order``.

Stages:

1. **Route.** ``Router.route(query, context=...)``. ``route`` first, then a
   ``corrections_applied`` notice when the router corrected spelling.
2. **Non-bound outcomes.** ``ROUTE_AMBIGUOUS`` asks (``clarify``, ``done``). Abstentions,
   out of coverage and unresolved refuse from templates (Slice 1 has no discovery).
3. **Read** (``ROUTE_BOUNDED``). ``partition_filter`` validates the result first. The scope is
   the bound coordinates and their descendants, minus the excluded ones and theirs; a bound
   coordinate inside another bound one adds nothing and is not read again. For each coordinate
   the instrument record alone is read first (``TextStore.instrument``): a title-only, repealed
   or out-of-date instrument is refused without reading its body. Only then is the subtree read.
4. **Status.** :func:`~chapterverse.status.decide_status` per bound coordinate; a status other
   than ``IN_FORCE`` refuses (``TEXT_NOT_HELD`` with its link). When several coordinates are
   bound and only some refuse, the answer goes ahead from the others and each refused one gets
   a ``status_excluded`` notice.
5. **Premise and windows.** ``Premise.from_records`` and ``build_windows`` per instrument, then
   :func:`select_windows` caps what the model sees (below). ``sources`` carries the selected
   windows. Only ``IN_FORCE`` windows go to the model and the auditor, so prospective or
   repealed text is never stated as law in force.
6. **Generate and audit.** ``ChatContinuationGenerator`` on Groq and Cloudflare, or
   ``ModalPathGenerator`` (true KV rollback) when Modal is the provider that would serve and its
   tokenizer and mask processor loaded. Each request gets its own ``RotationJudgeChat``, judge
   and verifier. Each decided sentence is emitted with its system-rendered citations.
7. **Failures.** ``AllProvidersUnavailable`` before any sentence gives ``extractive``
   (``providers_unavailable``, or ``provider_warming`` with a notice while Modal cold-starts);
   after a sentence it gives a ``providers_unavailable`` notice and the answer closes.
8. **Receipt.** The Answer Fact Object, then ``done`` with the timings.

Premise cap. Every block request resends the passages and every judge call sends candidate
windows, and Groq's free tier allows 8,000 tokens a minute. The rendered passages are capped at
:data:`PREMISE_BUDGET_TOKENS` (1,500 estimated tokens, about 6,000 characters) and
:data:`MAX_PROMPT_WINDOWS` (8) windows. With the instructions (about 250 tokens), the question,
a prefix of at most 512 answer tokens and 200 output tokens, a block request stays near 2,500
tokens, so a typical answer (two blocks and three or four judge calls) fits one minute's quota.
A subtree within the cap is sent whole (ERA 1996 s.124: six windows, about 3,000 characters).
A larger one, such as a whole Act, gets the windows with the best lexical overlap with the
question (the extractive span rule, ``chapterverse.extractive``), each trimmed to its span plus
300 characters of context, best first, until the budget is spent; they are then shown in
document order. Extractive mode is not used for this: its reasons mean "no model", and a model
is available. When no window shares a word with the question, the leading windows are used.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final, Literal

from legal_rag_router import (
    ParsedCitation,
    RouteContext,
    Router,
    RouteResult,
    RouteStatus,
    partition_filter,
)
from legal_rag_router.coordinate import Coordinate as RouterCoordinate
from legal_rag_verifier.citations import find_citations, is_relative
from legal_rag_verifier.corpus import instrument_coordinate
from legal_rag_verifier.premise import Passage, Premise
from symspellpy import SymSpell  # type: ignore[import-untyped]

from chapterverse.audit.continuation import ChatContinuationGenerator, GenerationSettings
from chapterverse.audit.modal_path import ModalPathGenerator
from chapterverse.audit.prompt import (
    CHARS_PER_TOKEN,
    CONTEXT_MARGIN_CHARS,
    estimate_tokens,
    render_passage,
    trim_window_text,
)
from chapterverse.bound_rank import InstrumentRanges, expand_siblings, rank_sections
from chapterverse.citations import instrument_name, provision_label, render_citation
from chapterverse.contracts import (
    AllProvidersUnavailable,
    AnswerFactObject,
    AnswerMode,
    ChatMode,
    ChatRequest,
    ChatResult,
    ClarifyEvent,
    Coordinate,
    DoneEvent,
    ErrorEvent,
    Event,
    ExtractiveEvent,
    ExtractiveReason,
    LabelledCoordinate,
    NoticeEvent,
    Policy,
    ProviderCall,
    ReceiptEvent,
    RefusalEvent,
    RenderedCitation,
    Rotation,
    RouteEvent,
    SentenceEvent,
    SentenceOut,
    SourcesEvent,
    TemporalStatus,
    TextStore,
    Timings,
    Window,
    sha256_hex,
)
from chapterverse.dense.colbert import ColbertScorer
from chapterverse.dense.retriever import DenseRetriever
from chapterverse.discovery import (
    ClarifyPrior,
    NoEvidence,
    Suggest,
    candidate_citation,
    check_out_of_scope,
    discover_step,
    is_named_private_document,
    remove_bare_section,
)
from chapterverse.extractive import (
    MAX_EXTRACTIVE_WINDOWS,
    extractive_answer,
    highlight_span,
    query_terms,
)
from chapterverse.intent import is_quote_request
from chapterverse.nlp import analyse
from chapterverse.normalise import Normalised, find_protected_spans, load_dictionary, normalise
from chapterverse.pii import Masked, mask_pii
from chapterverse.pit_limits import (
    PitLimitRow,
    PitLimits,
    build_pit_window,
    parse_exact_date,
    render_pit_citation,
    render_pit_sentence,
)
from chapterverse.providers.judge_chat import RotationJudgeChat
from chapterverse.providers.openai_compat import ProviderWarming
from chapterverse.providers.rotation import ProviderRotation
from chapterverse.ratelimit import (
    DEFAULT_DAILY_ASK_CAP,
    DEFAULT_GLOBAL_DAILY_ANSWERS,
    DEFAULT_HOSTING_SHARE,
    DailyBudgetStore,
    DailyCapStore,
)
from chapterverse.sections import section_coordinate
from chapterverse.status import StatusDecision, decide_status, instrument_status
from chapterverse.symspell_build import build_symspell_in_memory
from chapterverse.templates import (
    CLARIFY_RELATED_PROVISIONS,
    CLARIFY_WHICH_ACT,
    clarify_event,
    corrections_notice,
    daily_cap_notice,
    global_budget_notice,
    private_document_refusal,
    provider_fallback_notice,
    provider_warming_notice,
    providers_unavailable_notice,
    quote_truncated_notice,
    route_refusal,
    status_refusal,
)
from chapterverse.windows import build_windows

__all__ = [
    "MAX_CONTEXT_COORDINATES",
    "MAX_PROMPT_WINDOWS",
    "PREMISE_BUDGET_TOKENS",
    "TOP_SECTION_WINDOWS",
    "AskRequest",
    "ModalKV",
    "Outcome",
    "Pipeline",
    "PipelineConfig",
    "Selection",
    "StreamClosed",
    "hint_as_at",
    "merge_calls",
    "select_windows",
]

log = logging.getLogger(__name__)

PREMISE_BUDGET_TOKENS: Final = 1500
"""Estimated tokens of rendered passages sent to the model (module docstring)."""
MAX_PROMPT_WINDOWS: Final = 8
"""At most this many windows go to the model (the extractive cap too)."""
TOP_SECTION_WINDOWS: Final = 3
"""Maximum windows allocated to the top-ranked section in round 1 (requirement R8)."""
ROUND2_BREADTH_SECTIONS: Final = 6
"""Maximum ranked sections allocated one window each in round 2 before adding depth."""
UNTRIMMED_MIN_CHARS: Final = 2 * CONTEXT_MARGIN_CHARS
"""Windows longer than this stay untrimmed when the full text fits inside the budget."""
UNTRIMMED_MAX_CHARS: Final = 3200
"""Upper bound on untrimmed long windows so massive schedules remain highlight-trimmed."""
EXTENT_RESERVE_WINDOWS: Final = 2
"""Maximum window slots reserved for extent provisions on territorial queries."""
MAX_EXCEPTION_XREF_PROMOTIONS: Final = 3
"""Maximum cross-referencing exception/scope sections promoted when query asks about exceptions."""
RELAXED_XREF_MAX_CITED: Final = 8
"""Relaxed citation-count threshold for exception/scope xrefs (still filters repeal tables)."""
_STUB_WINDOW_MAX_CHARS: Final = 25
_XREF_BASE_MAX_CITED: Final = 2
_MIN_WINDOWS_TWO_EXTENT: Final = 4
MAX_CONTEXT_COORDINATES: Final = 10
"""Previous-turn coordinates accepted as routing context."""
_REL_SUBSECTION: Final = re.compile(
    r"\b(?:subsection|paragraph|sub-paragraph)\s*\(([0-9A-Za-z]+)\)",
    re.IGNORECASE,
)
_EXTENT_CUE_RE: Final = re.compile(
    r"\b(?:uk|u\.k\.(?!\w)|united\s+kingdom|great\s+britain|scotland|scottish"
    r"|northern\s+ireland|england|english|wales|welsh|nations?|jurisdictions?"
    r"|jurisdictional|extend(?:s|ed|ing)?|extent|territorial|territor(?:y|ies))\b",
    re.IGNORECASE,
)
_EXTENT_HEADING_RE: Final = re.compile(r"\bextent\b", re.IGNORECASE)
_TERRITORIAL_TEXT_RE: Final = re.compile(
    r"\b(?:extends?|extending)\s+(?:only\s+)?to\b|\bdoes\s+not\s+extend\b"
    r"|\bdo\s+not\s+extend\b|\b(?:scotland|northern\s+ireland|england|wales"
    r"|united\s+kingdom|great\s+britain)\b",
    re.IGNORECASE,
)
_TERRITORIAL_VERB_RE: Final = re.compile(
    r"\b(?:extends?|extending)\s+(?:only\s+)?to\b|\bdoes\s+not\s+extend\b|\bdo\s+not\s+extend\b",
    re.IGNORECASE,
)
_EXCEPTION_CUE_RE: Final = re.compile(
    r"\b(?:exceptions?|exclud(?:e[sd]?|ing)|exclusions?|exempt(?:s|ed|ing|ion|ions)?"
    r"|carve-?outs?|do\s+not\s+apply|does\s+not\s+apply|did\s+not\s+apply"
    r"|not\s+apply|scope|outside|disappl(?:y|ies|ied))\b",
    re.IGNORECASE,
)
_EXCEPTION_HEADING_RE: Final = re.compile(
    r"\b(?:scope|exceptions?|exclud(?:ed?|ing)|exclusions?|exempt(?:ion)?"
    r"|saving|savings|choice\s+of\s+law|international|application|outside)\b",
    re.IGNORECASE,
)
_EXCEPTION_TEXT_RE: Final = re.compile(
    r"\b(?:do\s+not\s+apply|does\s+not\s+apply|do\s+not\s+extend|does\s+not\s+extend"
    r"|do\s+not\s+operate|does\s+not\s+operate|does\s+not\s+affect|do\s+not\s+affect"
    r"|subject\s+to\s+(?:the\s+)?exceptions?|not\s+subject\s+to"
    r"|except(?:ed)?\s+(?:by|from|in|where)|save\s+(?:as|in\s+relation)"
    r"|exempt(?:ed)?\s+from|excluded\s+from)\b",
    re.IGNORECASE,
)
_REPEAL_AMEND_HEADING_RE: Final = re.compile(
    r"\b(?:repeals?|revocations?|amendments?\s+of\s+enactments?|consequential\s+amendments?)\b",
    re.IGNORECASE,
)
_NON_OPERATIVE_HEADING_RE: Final = re.compile(
    r"\b(?:repeals?|revocations?|amendments?\s+of\s+enactments?"
    r"|consequential\s+amendments?|transitional\s+provisions?)\b",
    re.IGNORECASE,
)
_NON_OPERATIVE_QUERY_RE: Final = re.compile(
    r"\b(?:repeals?|repealed|revocations?|revoked|consequential\s+amendments?|transitional)\b",
    re.IGNORECASE,
)
_EXTERNAL_ACT_FOLLOW_RE: Final = re.compile(
    r"^\s+of\s+(?:the\s+(?!this\b)(?:[A-Z]|said\s+Act)|that\s+Act"
    r"|any\s+(?:other\s+)?(?:Act|Order|Regulations|enactment)|an\s+Act)",
)
_SCOPE_ONLY_SUB_RE: Final = re.compile(
    r"^\s*(?:\(1\)\s*)?this\s+(?:section|regulation|article)\s+(?:applies|shall\s+apply)\s+to\b",
    re.IGNORECASE,
)
_DURATION_OR_FIGURE_RE: Final = re.compile(
    r"\b(?:year|years|month|months|week|weeks|day|days|£|\d+%)\b",
    re.IGNORECASE,
)
_OPERATIVE_RULE_SUB_RE: Final = re.compile(
    r"\b(?:shall\s+not\s+be\s+brought\s+after|period\s+applicable\s+is|that\s+period\s+is"
    r"|time\s+limit\s+(?:is|shall\s+be)|overriding\s+time\s+limit)\b",
    re.IGNORECASE,
)
_WHOLE_ACT_TERRITORIAL_LIMIT_RE: Final = re.compile(
    r"(?<!of\s)\b(?:this\s+Act|these\s+Regulations|this\s+Order)\b[^.]{0,140}"
    r"\b(?:does\s+not\s+extend|do\s+not\s+extend"
    r"|extends?\s+(?:to\s+[\w\s,]+?)?\s+only\b|extends?\s+only\s+to\b|but\s+not\s+to\b)",
    re.IGNORECASE,
)
_BLANKET_OVERRIDE_HEADING_RE: Final = re.compile(
    r"\b(?:special\s+time\s+limit|exceptions?|exclusions?)\b",
    re.IGNORECASE,
)
_BLANKET_OVERRIDE_TEXT_RE: Final = re.compile(
    r"\bnone\s+of\s+the\s+(?:time\s+limits|provisions)\s+given\s+in\s+the\s+preceding\b",
    re.IGNORECASE,
)
_DIRECT_OVERRIDE_TEXT_RE: Final = re.compile(
    r"\b(?:shall\s+not\s+apply|does\s+not\s+apply|do\s+not\s+apply|not\s+subject\s+to)\b",
    re.IGNORECASE,
)
_LONGSTOP_HEADING_RE: Final = re.compile(
    r"\boverriding\s+(?:time\s+)?limit\b|\blong-?stop\b",
    re.IGNORECASE,
)
_EXTENSION_HEADING_RE: Final = re.compile(
    r"\bextension\b.*\b(?:limitation|period|time\s+limit)\b",
    re.IGNORECASE,
)
_POSTPONEMENT_HEADING_RE: Final = re.compile(
    r"\b(?:postponement|suspension)\b.*\b(?:limitation|period|time\s+limit)\b",
    re.IGNORECASE,
)
_TIME_LIMIT_CONTEXT_RE: Final = re.compile(
    r"\b(?:limitation|time\s+limit|long-?stop|sue|bring\s+an?\s+action"
    r"|action\s+shall\s+not\s+be\s+brought)\b",
    re.IGNORECASE,
)

INCOMPLETE_NOTICE: Final = providers_unavailable_notice()
NO_TEXT_NOTICE: Final = NoticeEvent(
    code="no_text",
    message="The cited provision holds no text in force to answer from.",
)
CURRENT_TEXT_NOTICE: Final = NoticeEvent(
    code="current_text_only",
    message=(
        "The question asks about an earlier version. Only the current text is held, and the "
        "answer is from it."
    ),
)
ERROR_MESSAGE: Final = "The answer failed because of a fault in the service. Try again."


class StreamClosed(Exception):  # noqa: N818 - a signal, not an error
    """Raised by ``emit`` when the client has gone; the worker stops at once."""


# ---------------------------------------------------------------------------- inputs


@dataclass(frozen=True, slots=True, kw_only=True)
class AskRequest:
    """One question. ``query`` is never logged or stored: only its sha256 is."""

    query: str
    as_at: date | None = None
    context: tuple[Coordinate, ...] = ()
    selected_coordinate: Coordinate | None = None
    started: float = field(default_factory=time.perf_counter)
    """``time.perf_counter()`` when the request arrived; timings count from here."""
    client_key: str | None = None
    """``sha256(salt + client_ip)`` for the daily cap (requirements R2); never the raw IP."""
    net_class: str = "other"
    """The network class (``X-CV-Net-Class`` header); defaults to 'other'."""

    @property
    def query_sha256(self) -> str:
        return sha256_hex(self.query.encode("utf-8"))


@dataclass(frozen=True, slots=True, kw_only=True)
class PipelineConfig:
    premise_budget_tokens: int = PREMISE_BUDGET_TOKENS
    max_prompt_windows: int = MAX_PROMPT_WINDOWS
    mode: ChatMode = "short"
    generation: GenerationSettings = field(default_factory=GenerationSettings)
    auto_select: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ModalKV:
    """What the Modal KV path needs, loaded once at startup (``app.load_modal_kv``).

    ``make_backend`` builds a fresh ``ModalSGLangBackend`` for one answer; ``probe`` answers
    whether the server is up now (a cold server starts on it and the answer goes extractive).
    """

    make_backend: Callable[[], Any]
    probe: Callable[[], bool]
    provider: str = "modal"


# ---------------------------------------------------------------------------- outputs


@dataclass(slots=True)
class Outcome:
    """What one request did, for the app's log line (never the query)."""

    query_sha256: str
    route_status: str = ""
    mode: AnswerMode | Literal["error", "closed"] = "error"
    events: list[str] = field(default_factory=list)
    fact: AnswerFactObject | None = None
    first_source_ms: float | None = None
    first_sentence_ms: float | None = None
    first_supported_ms: float | None = None
    total_ms: float = 0.0
    windows_total: int = 0
    windows_sent: int = 0
    selection: str = ""
    failures: list[str] = field(default_factory=list)
    error: str | None = None
    stop_reason: str | None = None

    @property
    def sentences(self) -> tuple[SentenceOut, ...]:
        return self.fact.sentences if self.fact is not None else ()

    def summary(self) -> dict[str, Any]:
        """Loggable fields: hashes, counts, timings, provider names. No text."""
        sentences = self.sentences
        calls = self.fact.calls if self.fact is not None else ()
        return {
            "query_sha256": self.query_sha256,
            "route_status": self.route_status,
            "mode": self.mode,
            "events": len(self.events),
            "answer_id": self.fact.answer_id if self.fact is not None else None,
            "sentences": len(sentences),
            "refused": sum(s.verdict == "refused" for s in sentences),
            "rollbacks": sum(s.rollbacks for s in sentences),
            "windows": f"{self.windows_sent}/{self.windows_total}",
            "selection": self.selection,
            "calls": dict(Counter(f"{c.provider}:{c.purpose}" for c in calls)),
            "failures": dict(Counter(self.failures)),
            "first_source_ms": _round(self.first_source_ms),
            "first_sentence_ms": _round(self.first_sentence_ms),
            "first_supported_ms": _round(self.first_supported_ms),
            "total_ms": _round(self.total_ms),
            "error": self.error,
            "stop_reason": self.stop_reason,
        }


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


# ---------------------------------------------------------------------------- window cap


@dataclass(frozen=True, slots=True)
class Selection:
    """The windows sent to the model, renumbered ``P1..Pk`` in document order."""

    windows: tuple[Window, ...]
    strategy: Literal["all", "lexical", "leading", "none", "ranked"]
    total: int
    estimated_tokens: int


def _cost(window: Window) -> int:
    return estimate_tokens(render_passage(window)) + 1


def _renumber(windows: Iterable[Window]) -> tuple[Window, ...]:
    return tuple(dataclasses.replace(w, passage_id=f"P{i}") for i, w in enumerate(windows, start=1))


def _term_overlap(text: str, terms: frozenset[str]) -> int:
    lowered = text.lower()
    return sum(
        1
        for t in terms
        if re.search(rf"\b{re.escape(t[:5] if len(t) >= 5 else t)}", lowered)  # noqa: PLR2004
    )


_XrefScore = tuple[int, int, int, int, int]


def _section_root(sec_coord: Coordinate) -> Coordinate:
    inst = instrument_coordinate(sec_coord)
    prefix = f"{inst}/"
    if not sec_coord.startswith(prefix):
        return sec_coord
    first_seg = sec_coord[len(prefix) :].split("/", 1)[0]
    return f"{inst}/{first_seg}"


def _is_stub_section(sec_windows: Sequence[tuple[int, Window]]) -> bool:
    return bool(sec_windows) and all(
        len(w.text.strip()) <= _STUB_WINDOW_MAX_CHARS for _, w in sec_windows
    )


def _is_external_citation(text: str, end: int) -> bool:
    """True when a citation match is followed by 'of the <Other Act>'."""
    return bool(_EXTERNAL_ACT_FOLLOW_RE.match(text[end:]))


def _score_exception_window(w: Window, terms: frozenset[str], top_hits: int) -> _XrefScore:
    head_exc = int(bool(_EXCEPTION_HEADING_RE.search(w.heading)))
    text_exc = int(bool(_EXCEPTION_TEXT_RE.search(w.text)))
    h_ov = _term_overlap(w.heading, terms)
    t_ov = _term_overlap(w.text, terms)
    return (head_exc, text_exc, top_hits, h_ov, t_ov)


def _resolve_forward_targets(
    canonical: str,
    src_sec: Coordinate,
    by_sec: Mapping[Coordinate, Sequence[tuple[int, Window]]],
) -> list[Coordinate]:
    inst = instrument_coordinate(src_sec)
    base_tail = canonical.split("/", 1)[0]
    base_sec = section_coordinate(f"{inst}/{canonical}")
    if base_tail.startswith("sch"):
        if canonical != base_tail and base_sec in by_sec:
            return [base_sec]
        sch_root = f"{inst}/{base_tail}"
        sub_prefix = f"{sch_root}/"
        children = [s for s in by_sec if s.startswith(sub_prefix)]
        if children and (sch_root not in by_sec or _is_stub_section(by_sec[sch_root])):
            return children
        return [sch_root] if sch_root in by_sec else []
    return [base_sec] if base_sec in by_sec else []


def _collect_forward_xrefs(
    source_secs: Sequence[Coordinate],
    top_five: set[Coordinate],
    terms: frozenset[str],
    by_sec: Mapping[Coordinate, Sequence[tuple[int, Window]]],
) -> dict[Coordinate, _XrefScore]:
    forward_scores: dict[Coordinate, _XrefScore] = {}
    for src_sec in source_secs:
        for _, src_w in by_sec.get(src_sec, ()):
            if _REPEAL_AMEND_HEADING_RE.search(src_w.heading):
                continue
            for m in find_citations(src_w.text):
                if (
                    not m.canonical
                    or is_relative(m.canonical)
                    or _is_external_citation(src_w.text, m.end)
                ):
                    continue
                for target_sec in _resolve_forward_targets(m.canonical, src_sec, by_sec):
                    if target_sec == src_sec or target_sec in top_five:
                        continue
                    target_wins = by_sec.get(target_sec, ())
                    if not target_wins or _is_stub_section(target_wins):
                        continue
                    if any(_REPEAL_AMEND_HEADING_RE.search(tw.heading) for _, tw in target_wins):
                        continue
                    is_sch = _section_root(target_sec).rsplit("/", 1)[-1].startswith("sch")
                    is_scope_head = any(
                        _EXCEPTION_HEADING_RE.search(tw.heading) for _, tw in target_wins
                    )
                    if not (is_sch or is_scope_head):
                        continue
                    best = max(_score_exception_window(tw, terms, 1) for _, tw in target_wins)
                    prev = forward_scores.get(target_sec)
                    if prev is None or best > prev:
                        forward_scores[target_sec] = best
    return forward_scores


def _select_exception_promotions(
    backward_scores: Mapping[Coordinate, _XrefScore],
    forward_scores: Mapping[Coordinate, _XrefScore],
    ordered_secs: Sequence[Coordinate],
    by_sec: Mapping[Coordinate, Sequence[tuple[int, Window]]],
) -> list[Coordinate]:
    top_five = set(ordered_secs[:5])
    covered_roots = {_section_root(s) for s in top_five}
    rank_pos = {sec: pos for pos, sec in enumerate(ordered_secs)}

    def _sort_key(item: tuple[Coordinate, _XrefScore]) -> tuple[int, int, int, int, int]:
        sec, sc = item
        return (
            int(_section_root(sec) in covered_roots),
            -(sc[0] + sc[1]),
            -sc[2],
            -(sc[3] + sc[4]),
            rank_pos.get(sec, len(ordered_secs)),
        )

    sorted_back = [
        sec
        for sec, _ in sorted(backward_scores.items(), key=_sort_key)
        if sec in by_sec and sec not in top_five
    ]
    promoted: list[Coordinate] = []
    seen_roots: set[Coordinate] = set()
    for sec in sorted_back:
        root = _section_root(sec)
        if root not in seen_roots:
            promoted.append(sec)
            seen_roots.add(root)
            if len(promoted) >= MAX_EXCEPTION_XREF_PROMOTIONS:
                break
    for sec in sorted_back:
        if len(promoted) >= MAX_EXCEPTION_XREF_PROMOTIONS:
            break
        if sec not in promoted:
            promoted.append(sec)

    promoted_set = set(promoted)
    sorted_fwd = [
        sec
        for sec, _ in sorted(forward_scores.items(), key=_sort_key)
        if sec in by_sec and sec not in top_five and sec not in promoted_set
    ]
    promoted.extend(sorted_fwd[:1])
    return promoted


def _collect_backward_xrefs(
    windows: Sequence[Window],
    top_tails: Mapping[str, Coordinate],
    terms: frozenset[str],
    *,
    exception_mode: bool,
) -> tuple[dict[Coordinate, _XrefScore], set[int]]:
    max_cited = RELAXED_XREF_MAX_CITED if exception_mode else _XREF_BASE_MAX_CITED
    citing_windows: set[int] = set()
    citing_sec_score: dict[Coordinate, _XrefScore] = {}
    for idx, w in enumerate(windows):
        sec = section_coordinate(w.coordinate)
        cited_secs = {
            m.canonical.split("/", 1)[0]
            for m in find_citations(w.text)
            if m.canonical
            and not is_relative(m.canonical)
            and not _is_external_citation(w.text, m.end)
        }
        if not any(t in top_tails and top_tails[t] != sec for t in cited_secs):
            continue
        citing_windows.add(idx)
        if len(cited_secs) > max_cited:
            continue
        if exception_mode:
            if _REPEAL_AMEND_HEADING_RE.search(w.heading) or (
                len(w.text.strip()) <= _STUB_WINDOW_MAX_CHARS
            ):
                continue
            top_hits = sum(1 for t in top_tails if t in cited_secs and top_tails[t] != sec)
            score = _score_exception_window(w, terms, top_hits)
            if score[0] + score[1] + score[3] + score[4] < 1:
                continue
        else:
            h_ov = _term_overlap(w.heading, terms)
            t_ov = _term_overlap(w.text, terms)
            if h_ov + t_ov < 1:
                continue
            score = (0, 0, 0, h_ov, t_ov)
        prev = citing_sec_score.get(sec)
        if prev is None or score > prev:
            citing_sec_score[sec] = score
    return citing_sec_score, citing_windows


def _intra_instrument_xrefs(
    windows: Sequence[Window],
    ordered_secs: list[Coordinate],
    terms: frozenset[str],
    *,
    by_sec: Mapping[Coordinate, Sequence[tuple[int, Window]]],
    query: str = "",
) -> tuple[list[Coordinate], frozenset[int]]:
    """Find 1-hop intra-instrument cross-references to the top 3 ranked sections.

    Returns ``(updated_ordered_secs, citing_window_indices)``. By default at most one targeted
    citing section (citing <= 2 distinct sections in that window and overlapping the query) not
    already in the top 5 is promoted into position 3. When ``query`` asks about exceptions,
    exclusions or scope, the omnibus threshold and promotion cap are relaxed (up to 3
    cross-referencing sections plus 1-hop forward schedule/scope links).
    """
    exception_mode = bool(_EXCEPTION_CUE_RE.search(query))
    top_secs = ordered_secs[:3]
    top_tails = {s.rsplit("/", 1)[-1]: s for s in top_secs}
    citing_sec_score, citing_windows = _collect_backward_xrefs(
        windows, top_tails, terms, exception_mode=exception_mode
    )

    if (not exception_mode and len(ordered_secs) <= ROUND2_BREADTH_SECTIONS) or (
        exception_mode and len(by_sec) <= ROUND2_BREADTH_SECTIONS
    ):
        return list(ordered_secs), frozenset(citing_windows)

    if exception_mode:
        forward_sources = list(
            dict.fromkeys(
                [
                    *top_secs,
                    *(sec for sec, sc in citing_sec_score.items() if sc[0] > 0 or sc[1] > 0),
                ]
            )
        )
        forward_scores = _collect_forward_xrefs(
            forward_sources, set(ordered_secs[:5]), terms, by_sec
        )
        promotions = _select_exception_promotions(
            citing_sec_score, forward_scores, ordered_secs, by_sec
        )
    else:
        top_five = set(ordered_secs[:5])
        rank_pos = {sec: pos for pos, sec in enumerate(ordered_secs)}
        candidates = [
            sec
            for sec, _ in sorted(
                citing_sec_score.items(),
                key=lambda kv: (-kv[1][3], -kv[1][4], rank_pos.get(kv[0], len(ordered_secs))),
            )
            if sec in rank_pos and sec not in top_five
        ]
        promotions = candidates[:1]

    updated = list(ordered_secs)
    insert_at = min(3, len(updated))
    for extra in promotions:
        if extra in updated:
            updated.remove(extra)
            insert_at = min(insert_at, len(updated))
        updated.insert(insert_at, extra)
        insert_at += 1
    return updated, frozenset(citing_windows)


def _push_relative_refs(
    seed: tuple[int, Window, tuple[int, int] | None] | None,
    sub_to_item: Mapping[str, tuple[int, Window, tuple[int, int] | None]],
    push: Callable[[tuple[int, Window, tuple[int, int] | None]], None],
) -> None:
    if seed is None:
        return
    for match in _REL_SUBSECTION.finditer(seed[1].text):
        item = sub_to_item.get(match.group(1).lower())
        if item is not None:
            push(item)


def _push_operative_pair(
    scored: Sequence[tuple[int, Window, tuple[int, int] | None]],
    op1: tuple[int, Window, tuple[int, int] | None] | None,
    sub_to_item: Mapping[str, tuple[int, Window, tuple[int, int] | None]],
    push: Callable[[tuple[int, Window, tuple[int, int] | None]], None],
) -> None:
    if op1 is None or op1[1].status is not TemporalStatus.IN_FORCE:
        return
    push(op1)
    _push_relative_refs(op1, sub_to_item, push)
    if not (
        _SCOPE_ONLY_SUB_RE.search(op1[1].text) and not _DURATION_OR_FIGURE_RE.search(op1[1].text)
    ):
        return
    for item in scored:
        if item[1].status is TemporalStatus.IN_FORCE and _OPERATIVE_RULE_SUB_RE.search(
            item[1].text
        ):
            _push_relative_refs(item, sub_to_item, push)
            push(item)
            break


def _order_section_windows(
    sec_windows: Sequence[tuple[int, Window]],
    terms: frozenset[str],
    *,
    sec_coord: Coordinate = "",
    citing_windows: frozenset[int] = frozenset(),
) -> list[tuple[int, Window, tuple[int, int] | None]]:
    scored: list[tuple[int, Window, tuple[int, int] | None]] = []
    best_candidate: tuple[int, Window, tuple[int, int] | None] | None = None
    best_tuple = (-1, -1, -1)
    sub_to_item: dict[str, tuple[int, Window, tuple[int, int] | None]] = {}
    prefix = f"{sec_coord}/" if sec_coord else ""

    for idx, w in sec_windows:
        span, distinct, matches = highlight_span(w.text, terms)
        item = (idx, w, span)
        scored.append(item)
        if prefix and w.coordinate.startswith(prefix):
            sub_to_item[w.coordinate[len(prefix) :].lower()] = item
        if distinct > 0:
            tup = (w.status is TemporalStatus.IN_FORCE, distinct, matches)
            if tup > best_tuple:
                best_tuple = tup
                best_candidate = item

    ordered: list[tuple[int, Window, tuple[int, int] | None]] = []
    used: set[int] = set()

    def push(item: tuple[int, Window, tuple[int, int] | None]) -> None:
        if item[0] not in used:
            ordered.append(item)
            used.add(item[0])

    op1 = sub_to_item.get("1")
    prefer_op1 = False
    if (
        op1 is not None
        and op1[1].status is TemporalStatus.IN_FORCE
        and best_candidate is not None
        and best_candidate is not op1
    ):
        _, op1_cov, _ = highlight_span(f"{op1[1].heading} {op1[1].text}", terms)
        _, best_cov, _ = highlight_span(
            f"{best_candidate[1].heading} {best_candidate[1].text}", terms
        )
        prefer_op1 = op1_cov >= best_cov

    if prefer_op1 and best_candidate is not None:
        _push_operative_pair(scored, op1, sub_to_item, push)
        push(best_candidate)
    else:
        if best_candidate is not None:
            push(best_candidate)
        _push_operative_pair(scored, op1, sub_to_item, push)
    for item in scored:
        if item[0] in citing_windows:
            push(item)
            break
    if best_candidate is not None and best_candidate is not op1:
        _push_relative_refs(best_candidate, sub_to_item, push)
    for item in scored:
        push(item)
    return ordered


def _extent_reserved_items(
    by_sec: Mapping[Coordinate, Sequence[tuple[int, Window]]],
    ordered_secs: Sequence[Coordinate],
    terms: frozenset[str],
    query: str,
    max_windows: int,
) -> list[tuple[int, Window, tuple[int, int] | None]]:
    has_cue = bool(_EXTENT_CUE_RE.search(query))
    if max_windows < 2 or (not has_cue and max_windows <= MAX_PROMPT_WINDOWS):  # noqa: PLR2004
        return []
    rank_pos = {sec: pos for pos, sec in enumerate(ordered_secs)}
    extent_secs = [
        sec
        for sec, wins in by_sec.items()
        if any(_EXTENT_HEADING_RE.search(w.heading) for _, w in wins)
    ]
    if not extent_secs:
        return []
    extent_secs.sort(key=lambda s: rank_pos.get(s, len(ordered_secs)))

    def _extent_score(idx_w: tuple[int, Window]) -> tuple[bool, int, int, int, int, int]:
        idx, w = idx_w
        _, distinct, matches = highlight_span(w.text, terms)
        verb_hits = len(_TERRITORIAL_VERB_RE.findall(w.text))
        terr_hits = len(_TERRITORIAL_TEXT_RE.findall(w.text))
        return (
            w.status is TemporalStatus.IN_FORCE,
            verb_hits,
            terr_hits,
            distinct,
            matches,
            -idx,
        )

    if not has_cue:
        candidates = [
            (idx, w)
            for sec in extent_secs
            for idx, w in by_sec[sec]
            if w.status is TemporalStatus.IN_FORCE
            and _WHOLE_ACT_TERRITORIAL_LIMIT_RE.search(w.text)
        ]
        if not candidates:
            return []
        idx, w = max(candidates, key=_extent_score)
        span, _, _ = highlight_span(w.text, terms)
        return [(idx, w, span)]

    cap = min(EXTENT_RESERVE_WINDOWS, max(1, max_windows - 1))
    picks: list[tuple[int, Window, tuple[int, int] | None]] = []
    if len(extent_secs) == 1:
        wins = sorted(by_sec[extent_secs[0]], key=_extent_score, reverse=True)
        terr_wins = sum(1 for _, w in wins if _TERRITORIAL_TEXT_RE.search(w.text))
        want = min(cap, max(1, terr_wins)) if max_windows >= _MIN_WINDOWS_TWO_EXTENT else 1
        for idx, w in wins[:want]:
            span, _, _ = highlight_span(w.text, terms)
            picks.append((idx, w, span))
        return picks

    for sec in extent_secs[:cap]:
        idx, w = max(by_sec[sec], key=_extent_score)
        span, _, _ = highlight_span(w.text, terms)
        picks.append((idx, w, span))
    return picks


def _demote_non_operative_sections(
    ordered_secs: Sequence[Coordinate],
    by_sec: Mapping[Coordinate, Sequence[tuple[int, Window]]],
    query: str,
) -> list[Coordinate]:
    if _NON_OPERATIVE_QUERY_RE.search(query):
        return list(ordered_secs)
    operative: list[Coordinate] = []
    non_operative: list[Coordinate] = []
    for sec in ordered_secs:
        wins = by_sec.get(sec, ())
        if wins and any(_NON_OPERATIVE_HEADING_RE.search(w.heading) for _, w in wins):
            non_operative.append(sec)
        else:
            operative.append(sec)
    return operative + non_operative


def _is_scope_only_window(w: Window) -> bool:
    return bool(_SCOPE_ONLY_SUB_RE.search(w.text)) and not _DURATION_OR_FIGURE_RE.search(w.text)


def _is_time_limit_context(query: str, top_wins: Sequence[tuple[int, Window]]) -> bool:
    """True when the query or top-ranked section concerns statutory limitation periods."""
    return bool(_TIME_LIMIT_CONTEXT_RE.search(query)) or any(
        _TIME_LIMIT_CONTEXT_RE.search(w.heading) or _TIME_LIMIT_CONTEXT_RE.search(w.text)
        for _, w in top_wins
        if w.status is TemporalStatus.IN_FORCE
    )


def _broad_qualifier_items(
    by_sec: Mapping[Coordinate, Sequence[tuple[int, Window]]],
    ordered_secs: Sequence[Coordinate],
    section_lists: Sequence[list[tuple[int, Window, tuple[int, int] | None]]],
    terms: frozenset[str],
    *,
    query: str = "",
    max_windows: int,
) -> list[tuple[int, Window, tuple[int, int] | None]]:
    """Select one representative section per Act-wide statutory qualifier when expanded."""
    if max_windows <= MAX_PROMPT_WINDOWS or not ordered_secs:
        return []

    top_tail = ordered_secs[0].rsplit("/", 1)[-1]
    already_top = set(ordered_secs[:3])
    picked_secs = set(already_top)
    items_by_sec = dict(zip(ordered_secs, section_lists, strict=True))

    search_order = list(dict.fromkeys([*ordered_secs, *by_sec.keys()]))
    round2_covered = set(ordered_secs[:ROUND2_BREADTH_SECTIONS])
    unrepresented = [s for s in search_order if s not in round2_covered]
    in_round2 = list(ordered_secs[3:ROUND2_BREADTH_SECTIONS])
    candidates = [
        sec
        for sec in (*unrepresented, *in_round2)
        if sec not in picked_secs
        and (wins := by_sec.get(sec))
        and not _is_stub_section(wins)
        and not any(_NON_OPERATIVE_HEADING_RE.search(w.heading) for _, w in wins)
        and any(w.status is TemporalStatus.IN_FORCE for _, w in wins)
    ]

    def _section_items(
        sec: Coordinate, *, structural: bool = False
    ) -> list[tuple[int, Window, tuple[int, int] | None]]:
        if structural:
            return _order_section_windows(by_sec[sec], frozenset(), sec_coord=sec)
        existing = items_by_sec.get(sec)
        if existing is not None:
            return existing
        return _order_section_windows(by_sec[sec], terms, sec_coord=sec)

    out: list[tuple[int, Window, tuple[int, int] | None]] = []

    def _pick(
        pred: Callable[[Sequence[tuple[int, Window]]], bool],
        *,
        want_pair: bool = False,
    ) -> None:
        for sec in candidates:
            if sec in picked_secs:
                continue
            wins = by_sec[sec]
            if not pred(wins):
                continue
            items = _section_items(sec)
            in_force = [item for item in items if item[1].status is TemporalStatus.IN_FORCE]
            if not in_force:
                continue
            if want_pair:
                sub1 = next((item for item in in_force if item[1].coordinate == f"{sec}/1"), None)
                if sub1 is not None and _is_scope_only_window(sub1[1]):
                    structural_items = [
                        item
                        for item in _section_items(sec, structural=True)
                        if item[1].status is TemporalStatus.IN_FORCE
                    ]
                    if len(structural_items) >= 2:  # noqa: PLR2004
                        span_by_idx = {idx: span for idx, _, span in in_force}
                        picked_secs.add(sec)
                        for idx, w, _ in structural_items[:2]:
                            out.append((idx, w, span_by_idx.get(idx)))
                        return
            picked_secs.add(sec)
            take_two = (
                want_pair
                and len(in_force) >= 2  # noqa: PLR2004
                and _is_scope_only_window(in_force[0][1])
            )
            out.extend(in_force[: 2 if take_two else 1])
            return

    def _is_blanket_override(wins: Sequence[tuple[int, Window]]) -> bool:
        return any(_BLANKET_OVERRIDE_HEADING_RE.search(w.heading) for _, w in wins) and any(
            w.status is TemporalStatus.IN_FORCE and _BLANKET_OVERRIDE_TEXT_RE.search(w.text)
            for _, w in wins
        )

    def _is_direct_override(wins: Sequence[tuple[int, Window]]) -> bool:
        for _, w in wins:
            if w.status is not TemporalStatus.IN_FORCE or not _DIRECT_OVERRIDE_TEXT_RE.search(
                w.text
            ):
                continue
            cites_top = any(
                m.canonical
                and not is_relative(m.canonical)
                and not _is_external_citation(w.text, m.end)
                and m.canonical.split("/", 1)[0] == top_tail
                for m in find_citations(w.text)
            )
            if cites_top:
                return True
        return False

    _pick(_is_blanket_override, want_pair=True)
    _pick(_is_direct_override, want_pair=True)
    if _is_time_limit_context(query, by_sec.get(ordered_secs[0], ())):
        _pick(lambda wins: any(_LONGSTOP_HEADING_RE.search(w.heading) for _, w in wins))
        _pick(lambda wins: any(_EXTENSION_HEADING_RE.search(w.heading) for _, w in wins))
        _pick(lambda wins: any(_POSTPONEMENT_HEADING_RE.search(w.heading) for _, w in wins))
    return out


def _group_section_windows(
    windows: Sequence[Window],
    ranked_sections: Sequence[tuple[Coordinate, float]],
    terms: frozenset[str],
    *,
    query: str = "",
    max_windows: int = MAX_PROMPT_WINDOWS,
) -> tuple[
    list[list[tuple[int, Window, tuple[int, int] | None]]],
    list[tuple[int, Window, tuple[int, int] | None]],
    list[tuple[int, Window, tuple[int, int] | None]],
]:
    by_sec: dict[Coordinate, list[tuple[int, Window]]] = {}
    for idx, w in enumerate(windows):
        by_sec.setdefault(section_coordinate(w.coordinate), []).append((idx, w))

    ordered_secs: list[Coordinate] = []
    seen_sections: set[Coordinate] = set()
    for sec_coord, _ in ranked_sections:
        if sec_coord in seen_sections:
            continue
        seen_sections.add(sec_coord)
        if sec_coord in by_sec:
            ordered_secs.append(sec_coord)
        else:
            # Handle sub-section ranked keys or exact-prefix matches in synthetic tests.
            prefix = f"{sec_coord}/"
            matched = [
                (i, w)
                for i, w in enumerate(windows)
                if w.coordinate == sec_coord or w.coordinate.startswith(prefix)
            ]
            if matched:
                by_sec[sec_coord] = matched
                ordered_secs.append(sec_coord)

    if not ordered_secs:
        return [], [], []

    ordered_secs = _demote_non_operative_sections(ordered_secs, by_sec, query)
    ordered_secs, citing_windows = _intra_instrument_xrefs(
        windows, ordered_secs, terms, by_sec=by_sec, query=query
    )
    reserved_items = _extent_reserved_items(by_sec, ordered_secs, terms, query, max_windows)
    section_lists = [
        _order_section_windows(
            by_sec[sec_coord],
            terms,
            sec_coord=sec_coord,
            citing_windows=citing_windows,
        )
        for sec_coord in ordered_secs
    ]
    qualifier_items = _broad_qualifier_items(
        by_sec, ordered_secs, section_lists, terms, query=query, max_windows=max_windows
    )
    return section_lists, reserved_items, qualifier_items


def _add_round3_depth(
    section_lists: list[list[tuple[int, Window, tuple[int, int] | None]]],
    chosen: dict[int, Window],
    max_windows: int,
    try_add: Callable[[int, Window, tuple[int, int] | None], bool],
) -> None:
    depth_secs = section_lists[1 : min(len(section_lists), 3)]
    for _ in range(TOP_SECTION_WINDOWS - 1):
        for sec in depth_secs:
            if len(chosen) >= max_windows:
                return
            for item in sec:
                if item[0] not in chosen:
                    try_add(*item)
                    break


def _add_round4_remaining(
    section_lists: list[list[tuple[int, Window, tuple[int, int] | None]]],
    chosen: dict[int, Window],
    max_windows: int,
    try_add: Callable[[int, Window, tuple[int, int] | None], bool],
) -> None:
    sec_counts = [sum(1 for idx, _, _ in sec if idx in chosen) for sec in section_lists]

    def _round_robin(*, cap: int | None) -> None:
        while len(chosen) < max_windows:
            progressed = False
            for i, sec in enumerate(section_lists):
                if len(chosen) >= max_windows:
                    return
                if cap is not None and sec_counts[i] >= cap:
                    continue
                for item in sec:
                    if item[0] not in chosen and try_add(*item):
                        sec_counts[i] += 1
                        progressed = True
                        break
            if not progressed:
                return

    _round_robin(cap=1)
    _round_robin(cap=TOP_SECTION_WINDOWS)
    _round_robin(cap=None)


def _premise_passage(passage: Passage, window: Window) -> Passage:
    """Apply ``window.highlight`` trimming to ``passage`` so the judge sees the same text."""
    if window.highlight is None:
        return passage
    trimmed = trim_window_text(window.text, window.highlight)
    if trimmed == passage.text:
        return passage
    return dataclasses.replace(passage, text=trimmed, limbs=())


def _fill_tail_rank_order(
    section_lists: list[list[tuple[int, Window, tuple[int, int] | None]]],
    chosen: dict[int, Window],
    max_windows: int,
    try_add: Callable[[int, Window, tuple[int, int] | None], bool],
) -> None:
    for sec in section_lists:
        if len(chosen) >= max_windows:
            return
        for item in sec:
            if not try_add(*item) and len(chosen) >= max_windows:
                return


def _add_round2_and_qualifiers(
    section_lists: list[list[tuple[int, Window, tuple[int, int] | None]]],
    qualifier_items: Sequence[tuple[int, Window, tuple[int, int] | None]],
    chosen: dict[int, Window],
    max_windows: int,
    try_add: Callable[[int, Window, tuple[int, int] | None], bool],
) -> None:
    if qualifier_items:
        for next_section in section_lists[1:3]:
            if len(chosen) >= max_windows:
                return
            try_add(*next_section[0])
        for item in qualifier_items:
            if len(chosen) >= max_windows:
                return
            try_add(*item)
        round2_rest = section_lists[3:ROUND2_BREADTH_SECTIONS]
    else:
        round2_rest = section_lists[1:ROUND2_BREADTH_SECTIONS]

    for next_section in round2_rest:
        if len(chosen) >= max_windows:
            return
        try_add(*next_section[0])


def _allocate_ranked_windows(
    section_lists: list[list[tuple[int, Window, tuple[int, int] | None]]],
    max_windows: int,
    budget_tokens: int,
    reserved_items: Sequence[tuple[int, Window, tuple[int, int] | None]] = (),
    qualifier_items: Sequence[tuple[int, Window, tuple[int, int] | None]] = (),
) -> tuple[dict[int, Window], int]:
    chosen: dict[int, Window] = {}
    used = 0

    def try_add(idx: int, w: Window, span: tuple[int, int] | None) -> bool:
        nonlocal used
        if idx in chosen or len(chosen) >= max_windows:
            return False
        if UNTRIMMED_MIN_CHARS < len(w.text) <= UNTRIMMED_MAX_CHARS:
            full_win = dataclasses.replace(w, highlight=None)
            full_cost = _cost(full_win)
            if used + full_cost <= budget_tokens:
                chosen[idx] = full_win
                used += full_cost
                return True
        trimmed = dataclasses.replace(w, highlight=span) if span is not None else w
        cost = _cost(trimmed)
        if used + cost > budget_tokens:
            if chosen:
                return False
            frame = len(render_passage(dataclasses.replace(w, text="", highlight=None)))
            room = int(budget_tokens * CHARS_PER_TOKEN) - frame - CONTEXT_MARGIN_CHARS - 8
            trimmed = dataclasses.replace(w, highlight=(0, max(1, min(len(w.text), room))))
            cost = _cost(trimmed)
        chosen[idx] = trimmed
        used += cost
        return True

    if reserved_items:
        try_add(*section_lists[0][0])
        for item in reserved_items:
            if len(chosen) >= max_windows:
                break
            try_add(*item)

    # Round 1: top section gets up to TOP_SECTION_WINDOWS windows
    for item in section_lists[0][:TOP_SECTION_WINDOWS]:
        if not try_add(*item) and len(chosen) >= max_windows:
            break

    # Round 2: breadth ranks + optional broad statutory qualifiers
    _add_round2_and_qualifiers(section_lists, qualifier_items, chosen, max_windows, try_add)

    # Round 3 & 4: with expanded window budget (> MAX_PROMPT_WINDOWS), add depth for ranks 2-3
    # and fill remaining slots round-robin (preferring sections under TOP_SECTION_WINDOWS) so no
    # single section drains all tail slots; otherwise keep legacy rank-order tail fill.
    if max_windows > MAX_PROMPT_WINDOWS:
        _add_round3_depth(section_lists, chosen, max_windows, try_add)
        _add_round4_remaining(section_lists, chosen, max_windows, try_add)
    else:
        _fill_tail_rank_order(section_lists, chosen, max_windows, try_add)

    return chosen, used


def select_ranked_windows(
    windows: Sequence[Window],
    ranked_sections: Sequence[tuple[Coordinate, float]],
    query: str,
    *,
    budget_tokens: int = PREMISE_BUDGET_TOKENS,
    max_windows: int = MAX_PROMPT_WINDOWS,
) -> Selection:
    """Cap ``windows`` using section rank order spread across rounds (requirements R3, R8).

    Allocation over ranked sections runs in three rounds, each round in section rank order
    and respecting the token budget and window cap:
    (1) the top section gets up to ``TOP_SECTION_WINDOWS`` = 3 windows (its best-highlight
        window first, then its others in store order);
    (2) every next section gets its single best window (best highlight, else its first window);
    (3) any slots left go to further windows of the ranked sections in rank order.
    Final windows are returned in store order.
    """
    if budget_tokens < 1 or max_windows < 1:
        raise ValueError("budget_tokens and max_windows must be positive")
    if not windows:
        return Selection((), "none", 0, 0)
    full = sum(_cost(w) for w in windows)
    if full <= budget_tokens and len(windows) <= max_windows:
        return Selection(_renumber(windows), "all", len(windows), full)

    terms = query_terms(query)
    section_lists, reserved_items, qualifier_items = _group_section_windows(
        windows, ranked_sections, terms, query=query, max_windows=max_windows
    )
    if not section_lists:
        return select_windows(windows, query, budget_tokens=budget_tokens, max_windows=max_windows)

    chosen, used = _allocate_ranked_windows(
        section_lists,
        max_windows,
        budget_tokens,
        reserved_items=reserved_items,
        qualifier_items=qualifier_items,
    )
    if not chosen:
        return select_windows(windows, query, budget_tokens=budget_tokens, max_windows=max_windows)

    return Selection(_renumber(chosen[i] for i in sorted(chosen)), "ranked", len(windows), used)


def select_windows(
    windows: Sequence[Window],
    query: str,
    *,
    budget_tokens: int = PREMISE_BUDGET_TOKENS,
    max_windows: int = MAX_PROMPT_WINDOWS,
) -> Selection:
    """Cap ``windows`` for the prompt (module docstring, "Premise cap").

    Within the cap every window is kept, untrimmed. Over it, windows are ranked in force
    first, then by distinct query terms and matches (``extractive.highlight_span``), and added
    best first, each with its span as ``highlight`` (so the prompt trims it to the span and its
    margin), while they fit the budget. With no match at all, the leading windows are taken in
    order. A single window that alone passes the budget is trimmed to its start.

    Raises:
        ValueError: a non-positive budget or window count.
    """
    if budget_tokens < 1 or max_windows < 1:
        raise ValueError("budget_tokens and max_windows must be positive")
    if not windows:
        return Selection((), "none", 0, 0)
    full = sum(_cost(w) for w in windows)
    if full <= budget_tokens and len(windows) <= max_windows:
        return Selection(_renumber(windows), "all", len(windows), full)
    terms = query_terms(query)
    scored = []
    for index, window in enumerate(windows):
        span, distinct, matches = highlight_span(window.text, terms)
        scored.append(
            (window.status is not TemporalStatus.IN_FORCE, -distinct, -matches, index, span)
        )
    pool = [s for s in scored if s[1] < 0]
    strategy: Literal["lexical", "leading"] = "lexical"
    if not pool:
        strategy = "leading"
        pool = sorted(scored, key=lambda s: (s[0], s[3]))
    else:
        pool.sort(key=lambda s: s[:4])
    chosen: dict[int, Window] = {}
    used = 0
    for *_, index, span in pool:
        if len(chosen) >= max_windows:
            break
        window = windows[index]
        trimmed = dataclasses.replace(window, highlight=span) if span is not None else window
        cost = _cost(trimmed)
        if used + cost > budget_tokens:
            if chosen:
                continue
            # The best window alone is over budget: keep its start, cut to fit the budget
            # (the prompt keeps the highlight plus CONTEXT_MARGIN_CHARS after it).
            frame = len(render_passage(dataclasses.replace(window, text="", highlight=None)))
            room = int(budget_tokens * CHARS_PER_TOKEN) - frame - CONTEXT_MARGIN_CHARS - 8
            trimmed = dataclasses.replace(
                window, highlight=(0, max(1, min(len(window.text), room)))
            )
            cost = _cost(trimmed)
        chosen[index] = trimmed
        used += cost
    return Selection(_renumber(chosen[i] for i in sorted(chosen)), strategy, len(windows), used)


def merge_calls(
    generator_calls: Sequence[ProviderCall], judge_calls: Sequence[ProviderCall]
) -> tuple[ProviderCall, ...]:
    """The answer's calls in time order, judge entries taken from ``RotationJudgeChat``.

    The generator logs a placeholder for each judge reply (provider ``"unknown"``); the judge
    chat logs the same replies, in the same order, with the provider that served them. Each
    placeholder is replaced by its real record, so nothing is counted twice. If the counts
    differ (they never should), the generation calls come first, then the judge's.
    """
    placeholders = sum(c.purpose == "judge" for c in generator_calls)
    if placeholders != len(judge_calls):
        log.warning(
            "judge call count mismatch: %d placeholders, %d records",
            placeholders,
            len(judge_calls),
        )
        return tuple(c for c in generator_calls if c.purpose == "generate") + tuple(judge_calls)
    real = iter(judge_calls)
    return tuple(next(real) if c.purpose == "judge" else c for c in generator_calls)


# ---------------------------------------------------------------------------- the pipeline


@dataclass(slots=True)
class _Read:
    """What the read stage found for a bound result."""

    instruments: dict[Coordinate, dict[str, Any]] = field(default_factory=dict)
    rows: dict[Coordinate, list[dict[str, Any]]] = field(default_factory=dict)
    refused: list[tuple[StatusDecision, str]] = field(default_factory=list)
    """(decision, citation label) per refused bound coordinate."""


class _Stream:
    """Emits events in order, records their types and the first-source/sentence times."""

    def __init__(
        self, emit: Callable[[Event], None], request: AskRequest, outcome: Outcome
    ) -> None:
        self._emit = emit
        self.request = request
        self.outcome = outcome

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self.request.started) * 1000.0

    def __call__(self, event: Event) -> None:
        if event.type in ("sources", "extractive") and self.outcome.first_source_ms is None:
            self.outcome.first_source_ms = self.elapsed_ms()
        if event.type == "sentence":
            if self.outcome.first_sentence_ms is None:
                self.outcome.first_sentence_ms = self.elapsed_ms()
            assert isinstance(event, SentenceEvent)  # noqa: S101 - narrowed by type
            if event.sentence.verdict == "supported" and self.outcome.first_supported_ms is None:
                self.outcome.first_supported_ms = self.elapsed_ms()
        self._emit(event)
        self.outcome.events.append(event.type)

    def done(self) -> None:
        self.outcome.total_ms = self.elapsed_ms()
        self(
            DoneEvent(
                timings=Timings(
                    first_source_ms=_round(self.outcome.first_source_ms),
                    first_sentence_ms=_round(self.outcome.first_sentence_ms),
                    total_ms=round(self.outcome.total_ms, 1),
                )
            )
        )


class _Cancellable:
    """The request's view of the shared rotation: refuses every call once the client has gone,
    so no provider call (generation or judge) is spent on an answer nobody will read."""

    def __init__(self, inner: Rotation, cancelled: Callable[[], bool]) -> None:
        self.inner = inner
        self.cancelled = cancelled

    def complete(self, req: ChatRequest) -> ChatResult:
        if self.cancelled():
            raise StreamClosed
        return self.inner.complete(req)

    def available(self) -> list[str]:
        return self.inner.available()


def _available(rotation: Rotation, purpose: Literal["generate", "judge"]) -> list[str]:
    if isinstance(rotation, ProviderRotation):
        return rotation.available(purpose)
    return rotation.available()


def _warming(rotation: Rotation) -> bool:
    return isinstance(rotation, ProviderRotation) and bool(rotation.warming())


def _label(coordinate: Coordinate, instrument: Mapping[str, Any]) -> str:
    head = provision_label(coordinate)
    name = instrument_name(coordinate, instrument)
    return f"{head} {name}" if head else name


def _minimal(coordinates: Sequence[Coordinate]) -> list[Coordinate]:
    """Bound coordinates with those inside another bound one removed, order kept."""
    out: list[Coordinate] = []
    unique = list(dict.fromkeys(coordinates))
    for c in unique:
        inside = any(b != c and (c.startswith(b + "/")) for b in unique)
        if not inside:
            out.append(c)
    return out


def _excluded(coordinate: str, excluded: Sequence[Coordinate]) -> bool:
    return any(coordinate == e or coordinate.startswith(e + "/") for e in excluded)


_MONTH_NUMBERS: Final = {
    name: number
    for number, names in enumerate(
        (
            ("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"),
            ("may",), ("june", "jun"), ("july", "jul"), ("august", "aug"),
            ("september", "sept", "sep"), ("october", "oct"), ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}  # fmt: skip
_HINT_DATE: Final = re.compile(
    r"(?:(?P<d>\d{1,2})(?:st|nd|rd|th)?\s+)?(?:(?P<m>[a-z]+)\.?,?\s+)?(?P<y>(?:1[2-9]|20)\d\d)(?!\d)"
)


def hint_as_at(hint: str | None) -> date | None:
    """The earliest date of the period a router ``temporal_hint`` names, or None.

    "as at 1 January 2010" is 2010-01-01, "in force in March 2010" 2010-03-01, "as at 2010"
    2010-01-01. The earliest day is taken so that a question about any part of the period
    before the version held is refused (``HISTORY_NOT_HELD``), never answered from later text.
    """
    if not hint:
        return None
    match = _HINT_DATE.search(hint.lower())
    if match is None:
        return None
    month = _MONTH_NUMBERS.get(match.group("m") or "", 1)
    day = int(match.group("d")) if match.group("d") and match.group("m") in _MONTH_NUMBERS else 1
    try:
        return date(int(match.group("y")), month, day)
    except ValueError:
        return date(int(match.group("y")), month, 1)


def _where(exc: BaseException) -> str:
    """Exception class and the innermost frame, without the message (which could quote text)."""
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return type(exc).__name__
    last = frames[-1]
    return f"{type(exc).__name__} at {last.filename.rsplit('/', 1)[-1]}:{last.lineno}"


def _mask_query(text: str, masked: Masked) -> str:
    out = text
    for ph, orig in sorted(masked.reverse_map.items(), key=lambda item: len(item[1]), reverse=True):
        out = out.replace(orig, ph)
    return out


def _strip_trailing_choice(text: str, router: Router) -> str:
    """Strip a trailing `` (<citation>)`` added by ``composeChoiceQuery`` when it routes."""
    trimmed = text.rstrip()
    if not trimmed.endswith(")"):
        return text
    depth = 0
    start = -1
    for i in range(len(trimmed) - 1, -1, -1):
        ch = trimmed[i]
        if ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
            if depth == 0:
                start = i
                break
    if start <= 0 or not trimmed[start - 1].isspace():
        return text
    inner = trimmed[start + 1 : -1].strip()
    if not inner or router.route(inner).status is not RouteStatus.BOUNDED:
        return text
    return trimmed[:start].rstrip()


def _replace_citation_span(
    text: str,
    span: tuple[int, int],
    title_as_cited: str | None,
    provision: str | None,
    replacement: str,
    *,
    replace_whole_span: bool,
) -> str:
    """Substitute the unresolved citation (or its instrument title) inside ``text``."""
    start, end = span
    if replace_whole_span:
        return text[:start] + replacement + text[end:]
    segment = text[start:end]
    if title_as_cited:
        idx = segment.find(title_as_cited)
        if idx == -1:
            idx = segment.lower().find(title_as_cited.lower())
        if idx != -1:
            abs_start = start + idx
            abs_end = abs_start + len(title_as_cited)
            return text[:abs_start] + replacement + text[abs_end:]
    if provision is None:
        return text[:start] + replacement + text[end:]
    return text[:end] + f" {replacement}" + text[end:]


def _select_target_citations(
    base: str,
    base_result: RouteResult,
    sel: RouterCoordinate,
    router: Router,
) -> list[ParsedCitation]:
    """Return the unresolved citations in ``base_result`` targeted by ``sel``."""
    unresolved = [c for c in base_result.citations if c.resolution in ("not_in_index", "unlinked")]
    if len(unresolved) <= 1:
        return unresolved
    sel_str = str(sel)
    sel_inst = instrument_coordinate(sel_str)
    matched: list[ParsedCitation] = []
    for cit in unresolved:
        sub = router.route(base[cit.span[0] : cit.span[1]])
        cand_coords = [str(x.coordinate) for x in (*sub.suggestions, *sub.candidates)]
        cand_insts = {instrument_coordinate(coord) for coord in cand_coords}
        if sel_str in cand_coords or sel_inst in cand_insts:
            matched.append(cit)
    return matched


class Pipeline:
    """Runs the read path for one request at a time per call; one instance serves all
    requests (it holds only shared, thread-safe parts)."""

    def __init__(
        self,
        *,
        router: Router,
        store: TextStore,
        rotation: Rotation,
        policy: Policy,
        config: PipelineConfig | None = None,
        modal_kv: ModalKV | None = None,
        primary_provider: str | None = None,
        daily_caps: DailyCapStore | None = None,
        daily_ask_cap: int = DEFAULT_DAILY_ASK_CAP,
        daily_budget: DailyBudgetStore | None = None,
        global_daily_answers: int = DEFAULT_GLOBAL_DAILY_ANSWERS,
        hosting_share: float = DEFAULT_HOSTING_SHARE,
        clock: Callable[[], datetime] | None = None,
        dictionary: SymSpell | None = None,
        dense: DenseRetriever | None = None,
        colbert: ColbertScorer | None = None,
        bound_ranker: InstrumentRanges | None = None,
        clarify_prior: ClarifyPrior | None = None,
        pit_limits: PitLimits | None = None,
    ) -> None:
        self.router = router
        self.store = store
        self.rotation = rotation
        self.policy = policy
        self.config = config or PipelineConfig()
        self.modal_kv = modal_kv
        self.dense = dense
        self.colbert = colbert
        self.clarify_prior = clarify_prior
        self.pit_limits = pit_limits
        if bound_ranker is None:
            concepts = getattr(router, "concepts", None) or getattr(router, "_concepts", None)
            if concepts is not None:
                bound_ranker = InstrumentRanges()
                bound_ranker.start_background_build(concepts)
        self.bound_ranker = bound_ranker
        self._logged_bound_rank_fallback = False
        if primary_provider is None and isinstance(rotation, ProviderRotation):
            order = rotation.order("generate")
            primary_provider = order[0] if order else None
        self.primary_provider = primary_provider
        self.daily_caps = daily_caps
        self.daily_ask_cap = daily_ask_cap
        self.daily_budget = daily_budget
        self.global_daily_answers = global_daily_answers
        self.hosting_share = hosting_share
        self._clock = clock
        self.dictionary = dictionary
        self._vocabulary: frozenset[str] | None = None
        if (
            self.dictionary is not None
            and hasattr(self.dictionary, "words")
            and self.dictionary.words
        ):
            self._vocabulary = frozenset(k.lower() for k in self.dictionary.words)

    def _get_vocabulary(self) -> frozenset[str] | None:
        if self._vocabulary is None:
            dict_obj = self._get_dictionary()
            if dict_obj is not None and hasattr(dict_obj, "words") and dict_obj.words:
                self._vocabulary = frozenset(k.lower() for k in dict_obj.words)
        return self._vocabulary

    def _get_dictionary(self) -> SymSpell:
        if self.dictionary is not None:
            return self.dictionary
        env_dict = os.environ.get("SYMSPELL_DICT")
        if env_dict and Path(env_dict).is_file():
            self.dictionary = load_dictionary(Path(env_dict))
            return self.dictionary
        concepts = getattr(self.router, "_concepts", None) or getattr(self.router, "concepts", None)
        if concepts is not None:
            self.dictionary = build_symspell_in_memory(concepts)
        else:
            self.dictionary = SymSpell(max_dictionary_edit_distance=2, prefix_length=7)
        return self.dictionary

    def _current_utc_day(self) -> date:
        if self._clock is not None:
            return self._clock().astimezone(UTC).date()
        return datetime.now(UTC).date()

    def _log_bound_rank_fallback(self) -> None:
        if not self._logged_bound_rank_fallback:
            self._logged_bound_rank_fallback = True
            log.info("bound ranking not ready or unavailable; falling back to lexical selection")

    def _expand_bound_result(self, result: RouteResult, query: str) -> RouteResult:
        if not result.coordinates:
            return result
        expanded: list[str] = []
        for c in result.coordinates:
            expanded.extend(expand_siblings(query, str(c), self.store))
        if expanded and expanded != [str(c) for c in result.coordinates]:
            new_coords = tuple(RouterCoordinate.parse(s) for s in expanded)
            return dataclasses.replace(result, coordinates=new_coords)
        return result

    def __repr__(self) -> str:
        return f"Pipeline(rotation={self.rotation!r}, modal_kv={self.modal_kv is not None})"

    # ------------------------------------------------------------------ entry point

    def run(
        self,
        request: AskRequest,
        emit: Callable[[Event], None],
        cancelled: Callable[[], bool] = lambda: False,
    ) -> Outcome:
        """Answer ``request``, sending each event to ``emit``. Never raises.

        ``emit`` raises :class:`StreamClosed` when the client has gone; ``cancelled`` is
        polled at each sentence boundary. Either stops the work there, with no receipt.
        """
        outcome = Outcome(query_sha256=request.query_sha256)
        stream = _Stream(emit, request, outcome)
        try:
            self._run(request, stream, cancelled)
        except StreamClosed:
            outcome.mode = "closed"
            outcome.fact = None
        except Exception as exc:  # noqa: BLE001 - the stream must end legally whatever failed
            outcome.error = _where(exc)
            outcome.mode = "error"
            outcome.fact = None
            # No traceback or message: either could quote model text. Class and frame only.
            log.error(  # noqa: TRY400
                "pipeline failed: %s (query_sha256=%s)", outcome.error, outcome.query_sha256
            )
            if "done" not in outcome.events:
                try:
                    stream(ErrorEvent(code="internal_error", message=ERROR_MESSAGE))
                    stream.done()
                except StreamClosed:
                    outcome.mode = "closed"
        return outcome

    def _normalise_and_route(
        self, raw: str, context: RouteContext | None
    ) -> tuple[Normalised, Masked, RouteResult]:
        citation_spans = find_protected_spans(raw)
        analysis = analyse(raw, protected_spans=citation_spans)
        router_index = getattr(self.router, "index", None)
        vocab = self._get_vocabulary()
        masked = mask_pii(
            raw,
            analysis,
            router_index=router_index,
            protected_spans=citation_spans,
            vocabulary=vocab,
        )
        name_spans = list(masked.name_spans)

        dict_obj = self._get_dictionary()
        protect_spans = list(citation_spans) + name_spans
        norm = normalise(raw, dictionary=dict_obj, protect=protect_spans)
        norm_result = self.router.route(norm.text, context=context)
        return norm, masked, norm_result

    def _emit_route_with_corrections(
        self,
        stream: _Stream,
        result: RouteResult,
        norm_corrections: Sequence[tuple[str, str]],
    ) -> None:
        stream.outcome.route_status = result.status.value
        combined_corrections = tuple(
            dict.fromkeys((*norm_corrections, *((a, b) for a, b in result.corrections)))
        )
        route_event = RouteEvent.from_route_result(result)
        if combined_corrections:
            route_event = dataclasses.replace(route_event, corrections=combined_corrections)
        stream(route_event)

        notice = corrections_notice(combined_corrections)
        if notice is not None:
            stream(notice)

    def _handle_bare_section(
        self,
        stream: _Stream,
        query: str,
        result: RouteResult,
    ) -> None:
        cleaned = remove_bare_section(query, result.citations)
        router_index = getattr(self.router, "index", None)
        snapshot = getattr(router_index, "snapshot", "") or self.store.snapshot

        out_of_scope = check_out_of_scope(cleaned, snapshot)
        if out_of_scope is not None:
            stream(out_of_scope)
            self._receipt(stream, result, mode="refusal")
            return

        outcome = discover_step(
            self.router,
            cleaned,
            dense=self.dense,
            colbert=self.colbert,
            store=self.store,
            prior=self.clarify_prior,
        )
        if isinstance(outcome, RefusalEvent):  # out_of_scope
            stream(outcome)
            self._receipt(stream, result, mode="refusal")
            return

        if isinstance(outcome, Suggest) and outcome.candidates:
            clarify = ClarifyEvent(
                question=CLARIFY_RELATED_PROVISIONS,
                candidates=outcome.candidates,
            )
        else:
            clarify = ClarifyEvent(
                question=CLARIFY_WHICH_ACT,
                candidates=(),
            )

        stream.outcome.mode = "clarify"
        stream(clarify)
        stream.done()

    def _discover_or_refuse(
        self,
        stream: _Stream,
        raw: str,
        norm_text: str,
        norm_result: RouteResult,
        *,
        request: AskRequest,
        cancelled: Callable[[], bool],
        masked: Masked | None = None,
    ) -> None:
        router_index = getattr(self.router, "index", None)
        snapshot = getattr(router_index, "snapshot", "") or self.store.snapshot

        # R1 Private documents: provision_without_instrument (or ROUTE_UNRESOLVED)
        if is_named_private_document(raw, self.router) or is_named_private_document(
            norm_text, self.router
        ):
            stream(private_document_refusal(snapshot))
            self._receipt(stream, norm_result, mode="refusal")
            return

        out_of_scope = check_out_of_scope(raw, snapshot) or check_out_of_scope(norm_text, snapshot)
        if out_of_scope is not None:
            stream(out_of_scope)
            self._receipt(stream, norm_result, mode="refusal")
            return

        outcome = discover_step(
            self.router,
            norm_text,
            dense=self.dense,
            colbert=self.colbert,
            store=self.store,
            prior=self.clarify_prior,
        )
        if isinstance(outcome, RefusalEvent):  # out_of_scope
            stream(outcome)
            self._receipt(stream, norm_result, mode="refusal")
            return
        if isinstance(outcome, NoEvidence):
            stream(outcome.receipt)
            self._receipt(stream, norm_result, mode="refusal")
            return
        if isinstance(outcome, Suggest):
            if self.config.auto_select and outcome.auto_select and outcome.candidates:
                top = outcome.candidates[0]
                citation = candidate_citation(top.label)
                bound_result = self.router.route(f"{norm_text} ({citation})")
                if bound_result.status is RouteStatus.BOUNDED:
                    bound_result, bound_prompt, anchor_section = self._broaden_discovery_bound(
                        norm_text,
                        norm_text,
                        bound_result,
                        request=request,
                        context=None,
                        force_discovery=True,
                    )
                    bound_result = self._expand_bound_result(bound_result, bound_prompt)
                    self._bounded(
                        request,
                        bound_result,
                        stream,
                        cancelled,
                        masked=masked,
                        norm_text=bound_prompt,
                        selected=top,
                        alternatives=outcome.candidates,
                        anchor_section=anchor_section,
                    )
                    return
            stream.outcome.mode = "clarify"
            stream(outcome.clarify_event)
            stream.done()
            return

    def _handle_unresolved(
        self,
        stream: _Stream,
        raw: str,
        norm_text: str,
        norm_result: RouteResult,
        norm_corrections: Sequence[tuple[str, str]],
        *,
        request: AskRequest,
        cancelled: Callable[[], bool],
        masked: Masked | None = None,
    ) -> None:
        self._emit_route_with_corrections(stream, norm_result, norm_corrections)

        # R1 Private documents
        if (
            norm_result.reason == "provision_without_instrument"
            or norm_result.status is RouteStatus.UNRESOLVED
        ) and (
            is_named_private_document(raw, self.router)
            or is_named_private_document(norm_text, self.router)
        ):
            stream(private_document_refusal(self.store.snapshot))
            self._receipt(stream, norm_result, mode="refusal")
            return

        if norm_result.status is RouteStatus.AMBIGUOUS:
            if norm_result.reason == "provision_without_instrument":
                self._handle_bare_section(stream, norm_text, norm_result)
                return

            stream.outcome.mode = "clarify"
            stream(clarify_event(norm_result, router=self.router, store=self.store))
            stream.done()
            return

        if norm_result.status is RouteStatus.UNRESOLVED:
            if norm_result.reason == "provision_without_instrument":
                self._handle_bare_section(stream, norm_text, norm_result)
                return

            self._discover_or_refuse(
                stream,
                raw,
                norm_text,
                norm_result,
                request=request,
                cancelled=cancelled,
                masked=masked,
            )
            return

        stream(route_refusal(norm_result))
        self._receipt(stream, norm_result, mode="refusal")

    def _handle_raw_fallback(self, stream: _Stream, raw_result: RouteResult) -> None:
        stream.outcome.route_status = raw_result.status.value
        stream(RouteEvent.from_route_result(raw_result))

        if raw_result.status is RouteStatus.AMBIGUOUS:
            if raw_result.reason == "provision_without_instrument":
                # R1 Private documents
                if is_named_private_document(stream.request.query, self.router):
                    stream(private_document_refusal(self.store.snapshot))
                    self._receipt(stream, raw_result, mode="refusal")
                    return
                # R2 Bare section without a document
                self._handle_bare_section(stream, stream.request.query, raw_result)
                return

            stream.outcome.mode = "clarify"
            stream(clarify_event(raw_result, router=self.router, store=self.store))
            stream.done()
            return

        stream(route_refusal(raw_result))
        self._receipt(stream, raw_result, mode="refusal")

    @staticmethod
    def _rewrite_citations(
        base: str,
        targets: Sequence[ParsedCitation],
        replacement: str,
        *,
        replace_whole_span: bool,
    ) -> str:
        out = base
        for cit in sorted(targets, key=lambda c: c.span[0], reverse=True):
            out = _replace_citation_span(
                out,
                cit.span,
                cit.title_as_cited,
                cit.provision,
                replacement,
                replace_whole_span=replace_whole_span,
            )
        return out

    def _apply_selected_coordinate(
        self,
        raw: str,
        selected_coordinate: Coordinate,
        context: RouteContext | None,
    ) -> tuple[str, str, RouteResult] | None:
        """Rewrite unresolved citations using a validated user-selected coordinate."""
        try:
            parsed_sel = RouterCoordinate.parse(selected_coordinate)
        except ValueError:
            return None
        if self.router.route(selected_coordinate).status is not RouteStatus.BOUNDED:
            return None

        base = _strip_trailing_choice(raw, self.router)
        base_result = self.router.route(base, context=context)
        targets = _select_target_citations(base, base_result, parsed_sel, self.router)
        if not targets:
            fallback_query = f"{base} ({selected_coordinate})"
            fallback_res = self.router.route(fallback_query, context=context)
            return (
                (fallback_query, raw, fallback_res)
                if fallback_res.status is RouteStatus.BOUNDED
                else None
            )

        if parsed_sel.provision:
            rewritten = self._rewrite_citations(
                base, targets, selected_coordinate, replace_whole_span=True
            )
            return (rewritten, raw, self.router.route(rewritten, context=context))

        inst = self.store.instrument(selected_coordinate)
        raw_title = inst.get("title") if isinstance(inst, Mapping) else None
        title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
        resolved: tuple[str, str, RouteResult] | None = None
        if title:
            title_rewritten = self._rewrite_citations(
                base, targets, title, replace_whole_span=False
            )
            title_res = self.router.route(title_rewritten, context=context)
            if title_res.status in (RouteStatus.BOUNDED, RouteStatus.PROVISION_NOT_FOUND):
                resolved = (title_rewritten, title_rewritten, title_res)

        if resolved is None:
            coord_rewritten = self._rewrite_citations(
                base, targets, selected_coordinate, replace_whole_span=False
            )
            resolved = (coord_rewritten, raw, self.router.route(coord_rewritten, context=context))
        return resolved

    def _broaden_discovery_bound(
        self,
        raw: str,
        prompt_text: str,
        result: RouteResult,
        *,
        request: AskRequest,
        context: RouteContext | None,
        force_discovery: bool = False,
    ) -> tuple[RouteResult, str, Coordinate | None]:
        """Broaden a citationless discovery choice to its parent instrument with section anchor."""
        if result.status is not RouteStatus.BOUNDED or len(result.coordinates) != 1:
            return result, prompt_text, None
        coord = str(result.coordinates[0])
        inst_coord = instrument_coordinate(coord)
        base = raw if force_discovery else _strip_trailing_choice(raw, self.router)
        pit_as_at = (
            request.as_at if request.as_at is not None else parse_exact_date(result.temporal_hint)
        )
        pit_hit = (
            self.pit_limits is not None
            and pit_as_at is not None
            and not result.excluded
            and self.pit_limits.lookup(coord, pit_as_at) is not None
        )
        if (
            coord == inst_coord
            or (not force_discovery and base == raw)
            or is_quote_request(base)
            or pit_hit
        ):
            return result, prompt_text, None

        if not force_discovery:
            base_result = self.router.route(base, context=context)
            if base_result.status is not RouteStatus.UNRESOLVED or base_result.citations:
                return result, prompt_text, None

        inst_result = self.router.route(inst_coord, context=context)
        if inst_result.status is not RouteStatus.BOUNDED:
            return result, prompt_text, None

        broadened = dataclasses.replace(
            inst_result,
            temporal_hint=result.temporal_hint,
            repealed=result.repealed,
            excluded=result.excluded,
            corrections=result.corrections,
            messages=result.messages,
        )
        return broadened, base, section_coordinate(coord)

    def _run(self, request: AskRequest, stream: _Stream, cancelled: Callable[[], bool]) -> None:
        raw = request.query
        prompt_text = raw
        context = RouteContext(coordinates=request.context) if request.context else None

        # R2: Route the RAW query first.
        raw_result = self.router.route(raw, context=context)
        if raw_result.status is not RouteStatus.BOUNDED and request.selected_coordinate is not None:
            resolved = self._apply_selected_coordinate(raw, request.selected_coordinate, context)
            if resolved is not None:
                raw, prompt_text, raw_result = resolved

        # If the raw result is ROUTE_BOUNDED, use it and the raw text;
        # spelling correction is not applied and no corrections notice is sent.
        if raw_result.status is RouteStatus.BOUNDED:
            raw_result, prompt_text, anchor_section = self._broaden_discovery_bound(
                raw, prompt_text, raw_result, request=request, context=context
            )
            raw_result = self._expand_bound_result(raw_result, prompt_text)
            stream.outcome.route_status = raw_result.status.value
            stream(RouteEvent.from_route_result(raw_result))
            self._bounded(
                request,
                raw_result,
                stream,
                cancelled,
                norm_text=prompt_text,
                anchor_section=anchor_section,
            )
            return

        norm, masked, norm_result = self._normalise_and_route(raw, context)

        # R2: use the normalised result only if it is ROUTE_BOUNDED,
        # or if the raw result was ROUTE_UNRESOLVED (then discovery runs on the normalised text);
        # in every other case keep the raw result (raw abstentions and clarifications stand).
        if norm_result.status is RouteStatus.BOUNDED:
            norm_result = self._expand_bound_result(norm_result, raw)
            self._emit_route_with_corrections(stream, norm_result, norm.corrections)
            self._bounded(
                request, norm_result, stream, cancelled, masked=masked, norm_text=norm.text
            )
            return

        if raw_result.status is RouteStatus.UNRESOLVED:
            self._handle_unresolved(
                stream,
                raw,
                norm.text,
                norm_result,
                norm.corrections,
                request=request,
                cancelled=cancelled,
                masked=masked,
            )
            return

        self._handle_raw_fallback(stream, raw_result)

    # ------------------------------------------------------------------ bound

    def _read(self, request: AskRequest, result: RouteResult) -> _Read:
        partition_filter(result)  # validates every coordinate; raises FilterError
        expanded: list[str] = []
        for c in result.coordinates:
            expanded.extend(expand_siblings(request.query, str(c), self.store))
        bound = _minimal([str(c) for c in (expanded or result.coordinates)])
        excluded = [str(c) for c in result.excluded]
        read = _Read()
        for coordinate in bound:
            inst = self.store.instrument(coordinate)
            if inst is None:
                raise LookupError("the router bound an instrument the store does not hold")
            inst_coordinate = str(inst.get("coordinate") or instrument_coordinate(coordinate))
            read.instruments.setdefault(inst_coordinate, inst)
            label = _label(coordinate, inst)
            # Instrument-level status from the record alone: no body read when it refuses.
            head = instrument_status(
                inst, as_at=request.as_at, repealed=result.repealed, coordinate=coordinate
            )
            if head.status is not TemporalStatus.IN_FORCE:
                read.refused.append((head, label))
                continue
            rows = self.store.get(coordinate)
            decision = decide_status(
                rows, coordinate, as_at=request.as_at, repealed=result.repealed
            )
            if decision.status is not TemporalStatus.IN_FORCE:
                read.refused.append((decision, label))
                continue
            kept = read.rows.setdefault(inst_coordinate, [inst])
            seen = {str(r.get("coordinate")) for r in kept[1:]}
            for row in rows:
                if row.get("record_type") == "instrument":
                    continue
                row_coord = str(row.get("coordinate"))
                if row_coord in seen or _excluded(row_coord, excluded):
                    continue
                seen.add(row_coord)
                kept.append(row)
        return read

    def _budget_notice(self, request: AskRequest, today: date) -> NoticeEvent | None:
        if (
            request.client_key is not None
            and self.daily_caps is not None
            and self.daily_ask_cap > 0
            and self.daily_caps.get(request.client_key, today) >= self.daily_ask_cap
        ):
            return daily_cap_notice()

        if self.daily_budget is not None and self.global_daily_answers > 0:
            budget = self.daily_budget.get(today)
            hosting_cap = int(self.global_daily_answers * self.hosting_share)
            is_hosting = request.net_class == "hosting"
            over_global = budget.total >= self.global_daily_answers
            over_hosting = is_hosting and budget.hosting >= hosting_cap
            if over_global or over_hosting:
                return global_budget_notice()

        return None

    def _bounded(  # noqa: PLR0912, PLR0915
        self,
        request: AskRequest,
        result: RouteResult,
        stream: _Stream,
        cancelled: Callable[[], bool],
        *,
        masked: Masked | None = None,
        norm_text: str | None = None,
        selected: LabelledCoordinate | None = None,
        alternatives: tuple[LabelledCoordinate, ...] = (),
        anchor_section: Coordinate | None = None,
    ) -> None:
        if masked is None:
            citation_spans = find_protected_spans(request.query)
            analysis = analyse(request.query, protected_spans=citation_spans)
            vocab = self._get_vocabulary()
            masked = mask_pii(
                request.query,
                analysis,
                router_index=getattr(self.router, "index", None),
                protected_spans=citation_spans,
                vocabulary=vocab,
            )
        if norm_text is None:
            norm_text = request.query
        pit_as_at = (
            request.as_at if request.as_at is not None else parse_exact_date(result.temporal_hint)
        )
        if request.as_at is None and result.temporal_hint:
            as_at = hint_as_at(result.temporal_hint)
            if as_at is None:
                stream(CURRENT_TEXT_NOTICE)
            else:
                request = dataclasses.replace(request, as_at=as_at)
        if self.pit_limits is not None and pit_as_at is not None and not result.excluded:
            partition_filter(result)
            pit_bound = _minimal([str(c) for c in result.coordinates])
            if len(pit_bound) == 1:
                pit_row = self.pit_limits.lookup(pit_bound[0], pit_as_at)
                if pit_row is not None:
                    self._answer_pit_limit(stream, result, pit_bound[0], pit_as_at, pit_row)
                    return
        read = self._read(request, result)
        version_dates = {
            c: (v if isinstance(v := inst.get("version_date"), str) else None)
            for c, inst in read.instruments.items()
        }
        if not read.rows:
            decision, label = read.refused[0]
            stream(status_refusal(decision, subject=label, snapshot=self.store.snapshot))
            self._receipt(stream, result, mode="refusal", version_dates=version_dates)
            return
        for decision, label in read.refused:
            message = status_refusal(decision, subject=label, snapshot=self.store.snapshot).message
            stream(NoticeEvent(code="status_excluded", message=message))

        windows, passages, titles, citations, provisions = self._windows(request, result, read)
        bound = _minimal([str(c) for c in result.coordinates])
        if (
            windows
            and is_quote_request(norm_text)
            and bound
            and all(c != instrument_coordinate(c) for c in bound)
        ):
            shown = _renumber(
                dataclasses.replace(w, highlight=None) for w in windows[:MAX_EXTRACTIVE_WINDOWS]
            )
            stream.outcome.windows_total = len(windows)
            stream.outcome.windows_sent = len(shown)
            stream.outcome.selection = "quote"
            stream(SourcesEvent(windows=shown, selected=selected, alternatives=alternatives))
            stream(ExtractiveEvent(reason="quote_requested", windows=shown))
            if len(windows) > MAX_EXTRACTIVE_WINDOWS:
                stream(quote_truncated_notice(len(shown), len(windows)))
            self._receipt(
                stream,
                result,
                mode="extractive",
                version_dates=version_dates,
                passages={w.passage_id: w.coordinate for w in shown},
                spans={},
            )
            return
        selection = self._select_windows_for_bound(
            windows, norm_text, bound, anchor_section=anchor_section
        )
        stream.outcome.windows_total = selection.total
        stream.outcome.windows_sent = len(selection.windows)
        stream.outcome.selection = selection.strategy
        shown = selection.windows
        stream(SourcesEvent(windows=shown, selected=selected, alternatives=alternatives))
        model_windows = tuple(w for w in shown if w.status is TemporalStatus.IN_FORCE)
        spans = {w.coordinate: w.highlight for w in shown if w.highlight is not None}
        passage_map = {w.passage_id: w.coordinate for w in shown}
        if not model_windows:
            stream(NO_TEXT_NOTICE)
            self._receipt(
                stream,
                result,
                mode="generated",
                version_dates=version_dates,
                passages=passage_map,
                spans=spans,
            )
            return
        premise = Premise(
            tuple(_premise_passage(passages[w.coordinate], w) for w in model_windows),
            frozenset(citations),
            tuple(dict.fromkeys(titles)),
        )
        today = self._current_utc_day()
        notice = self._budget_notice(request, today)
        if notice is not None:
            stream(notice)
            spans = self._extractive(
                stream, request, model_windows, "providers_unavailable", query=norm_text
            )
            self._receipt(
                stream,
                result,
                mode="extractive",
                version_dates=version_dates,
                passages=passage_map,
                spans=spans,
            )
            return

        mode, sentences, calls, extra_spans = self._answer(
            request,
            stream,
            cancelled=cancelled,
            premise=premise,
            windows=model_windows,
            read=read,
            provisions=provisions,
            masked=masked,
            norm_text=norm_text,
        )
        if mode == "generated" and bool(calls):
            if (
                request.client_key is not None
                and self.daily_caps is not None
                and self.daily_ask_cap > 0
            ):
                self.daily_caps.increment(request.client_key, today)
            if self.daily_budget is not None and self.global_daily_answers > 0:
                self.daily_budget.increment(today, hosting=(request.net_class == "hosting"))
        spans.update(extra_spans)
        self._receipt(
            stream,
            result,
            mode=mode,
            version_dates=version_dates,
            passages=passage_map,
            spans=spans,
            sentences=sentences,
            calls=calls,
        )

    def _select_windows_for_bound(
        self,
        windows: Sequence[Window],
        norm_text: str,
        bound: list[str],
        *,
        anchor_section: Coordinate | None = None,
    ) -> Selection:
        is_whole_instrument = len(bound) == 1 and len(bound[0].split("/")) in (4, 5)
        full_cost = sum(_cost(w) for w in windows)
        windows_fit = (
            full_cost <= self.config.premise_budget_tokens
            and len(windows) <= self.config.max_prompt_windows
        )
        if not is_whole_instrument or windows_fit:
            return select_windows(
                windows,
                norm_text,
                budget_tokens=self.config.premise_budget_tokens,
                max_windows=self.config.max_prompt_windows,
            )

        ranked_sections: list[tuple[Coordinate, float]] = []
        if self.bound_ranker is not None and self.bound_ranker.ready:
            concepts = getattr(self.router, "concepts", None) or getattr(
                self.router, "_concepts", None
            )
            if concepts is not None:
                ranked_sections = rank_sections(
                    norm_text,
                    bound[0],
                    concepts=concepts,
                    ranges=self.bound_ranker,
                    dense=self.dense,
                )
        if ranked_sections:
            if anchor_section is not None:
                top_score = ranked_sections[0][1] + 1.0
                ranked_sections = [
                    (anchor_section, top_score),
                    *((c, s) for c, s in ranked_sections if c != anchor_section),
                ]
            return select_ranked_windows(
                windows,
                ranked_sections,
                norm_text,
                budget_tokens=self.config.premise_budget_tokens,
                max_windows=self.config.max_prompt_windows,
            )

        self._log_bound_rank_fallback()
        return select_windows(
            windows,
            norm_text,
            budget_tokens=self.config.premise_budget_tokens,
            max_windows=self.config.max_prompt_windows,
        )

    def _windows(
        self, request: AskRequest, result: RouteResult, read: _Read
    ) -> tuple[
        list[Window],
        dict[Coordinate, Passage],
        list[str],
        set[str],
        dict[Coordinate, dict[str, Any]],
    ]:
        windows: list[Window] = []
        passages: dict[Coordinate, Passage] = {}
        titles: list[str] = []
        citations: set[str] = set()
        provisions: dict[Coordinate, dict[str, Any]] = {}
        for rows in read.rows.values():
            premise = Premise.from_records(rows)
            titles.extend(premise.titles)
            citations |= premise.citations
            for row in rows[1:]:
                provisions.setdefault(str(row["coordinate"]), row)
            for passage in premise.passages:
                if passage.coordinate:
                    passages.setdefault(passage.coordinate, passage)
            windows.extend(
                build_windows(premise, rows, as_at=request.as_at, repealed=result.repealed)
            )
        return windows, passages, titles, citations, provisions

    # ------------------------------------------------------------------ generation

    def _select_modal_kv(self, gen_ready: Sequence[str], stream: _Stream) -> bool | None:
        """Return True for Modal KV, False for chat rotation, or None if cold with no fallback."""
        if self.modal_kv is None or gen_ready[0] != self.modal_kv.provider:
            return False
        if self.modal_kv.probe():
            return True
        stream.outcome.failures.append(f"{self.modal_kv.provider}:warming")
        return False if len(gen_ready) > 1 else None

    def _answer(
        self,
        request: AskRequest,
        stream: _Stream,
        *,
        cancelled: Callable[[], bool],
        premise: Premise,
        windows: tuple[Window, ...],
        read: _Read,
        provisions: Mapping[Coordinate, Mapping[str, Any]],
        masked: Masked,
        norm_text: str,
    ) -> tuple[
        AnswerMode,
        tuple[SentenceOut, ...],
        tuple[ProviderCall, ...],
        dict[Coordinate, tuple[int, int]],
    ]:
        """Generate and audit; returns the mode, sentences, calls and extractive spans."""
        masked_query = _mask_query(norm_text, masked)

        if not (gen_ready := _available(self.rotation, "generate")) or not _available(
            self.rotation, "judge"
        ):
            reason: ExtractiveReason = (
                "provider_warming" if _warming(self.rotation) else "providers_unavailable"
            )
            stream.outcome.failures.append("none_available")
            return (
                "extractive",
                (),
                (),
                self._extractive(stream, request, windows, reason, query=norm_text),
            )

        rotation = _Cancellable(self.rotation, cancelled)
        judge_chat = RotationJudgeChat(rotation)
        by_id = {w.passage_id: w for w in windows}
        sentences: list[SentenceOut] = []
        noticed = False

        def deliver(sentence: SentenceOut, gen_calls: Sequence[ProviderCall]) -> None:
            nonlocal noticed
            if cancelled():
                raise StreamClosed
            if not noticed:
                noticed = True
                first = next((c for c in gen_calls if c.purpose == "generate"), None)
                if (
                    first is not None
                    and self.primary_provider is not None
                    and first.provider != self.primary_provider
                ):
                    stream(provider_fallback_notice())
            sentences.append(sentence)
            self._deliver_sentence(
                stream, sentence, by_id=by_id, read=read, provisions=provisions, masked=masked
            )

        use_modal = self._select_modal_kv(gen_ready, stream)
        if use_modal is None:
            spans = self._extractive(stream, request, windows, "provider_warming", query=norm_text)
            return "extractive", (), (), spans
        generator: ChatContinuationGenerator | ModalPathGenerator | None = None
        try:
            if use_modal:
                assert self.modal_kv is not None  # noqa: S101 - checked above
                modal_gen = ModalPathGenerator(
                    self.modal_kv.make_backend(),
                    judge_chat,
                    self.policy,
                    query=masked_query,
                    premise=premise,
                    windows=windows,
                    mode=self.config.mode,
                    on_sentence=lambda s: deliver(s, modal_gen.calls),
                    started=request.started,
                    answer_budget_s=self.config.generation.answer_budget_s,
                )
                generator = modal_gen
                for _ in modal_gen:  # sentences were delivered by on_sentence as decided
                    pass
            else:
                chat_gen = ChatContinuationGenerator(
                    rotation,
                    judge_chat,
                    self.policy,
                    query=masked_query,
                    premise=premise,
                    windows=windows,
                    mode=self.config.mode,
                    settings=self.config.generation,
                    started=request.started,
                    answer_budget_s=self.config.generation.answer_budget_s,
                )
                generator = chat_gen
                for sentence in chat_gen:
                    deliver(sentence, chat_gen.calls)
        except AllProvidersUnavailable as exc:
            stream.outcome.failures.extend(f"{f.provider}:{f.kind}" for f in exc.failures)
            if generator is not None and generator.stop_reason is not None:
                stream.outcome.stop_reason = generator.stop_reason
            warming = any(isinstance(f, ProviderWarming) for f in exc.failures)
            reason = "provider_warming" if warming else "providers_unavailable"
            return self._incomplete_answer(
                stream,
                request,
                windows=windows,
                norm_text=norm_text,
                sentences=sentences,
                generator=generator,
                judge_chat=judge_chat,
                reason=reason,
            )
        assert generator is not None  # noqa: S101 - set before iterating
        stream.outcome.stop_reason = generator.stop_reason
        if generator.stop_reason == "time_budget":
            if not sentences:
                stream.outcome.failures.append("time_budget")
            return self._incomplete_answer(
                stream,
                request,
                windows=windows,
                norm_text=norm_text,
                sentences=sentences,
                generator=generator,
                judge_chat=judge_chat,
                reason="providers_unavailable",
            )
        return "generated", tuple(sentences), merge_calls(generator.calls, judge_chat.calls), {}

    def _deliver_sentence(
        self,
        stream: _Stream,
        sentence: SentenceOut,
        *,
        by_id: Mapping[str, Window],
        read: _Read,
        provisions: Mapping[Coordinate, Mapping[str, Any]],
        masked: Masked,
    ) -> None:
        unmasked_text = masked.unmask(sentence.text)
        user_sentence = dataclasses.replace(sentence, text=unmasked_text)
        stream(
            SentenceEvent(
                sentence=user_sentence, citations=self._cite(sentence, by_id, read, provisions)
            )
        )

    def _incomplete_answer(
        self,
        stream: _Stream,
        request: AskRequest,
        *,
        windows: Sequence[Window],
        norm_text: str,
        sentences: Sequence[SentenceOut],
        generator: ChatContinuationGenerator | ModalPathGenerator | None,
        judge_chat: RotationJudgeChat,
        reason: ExtractiveReason,
    ) -> tuple[
        AnswerMode,
        tuple[SentenceOut, ...],
        tuple[ProviderCall, ...],
        dict[Coordinate, tuple[int, int]],
    ]:
        done_calls = merge_calls(generator.calls if generator is not None else (), judge_chat.calls)
        if not sentences:
            return (
                "extractive",
                (),
                done_calls,
                self._extractive(stream, request, windows, reason, query=norm_text),
            )
        stream(INCOMPLETE_NOTICE)
        return "generated", tuple(sentences), done_calls, {}

    def _extractive(
        self,
        stream: _Stream,
        request: AskRequest,
        windows: Sequence[Window],
        reason: ExtractiveReason,
        query: str | None = None,
    ) -> dict[Coordinate, tuple[int, int]]:
        if reason == "provider_warming":
            stream(provider_warming_notice())
        q = query or request.query
        event = extractive_answer(windows, q, reason, max_windows=self.config.max_prompt_windows)
        stream(event)
        return {w.coordinate: w.highlight for w in event.windows if w.highlight is not None}

    def _cite(
        self,
        sentence: SentenceOut,
        by_id: Mapping[str, Window],
        read: _Read,
        provisions: Mapping[Coordinate, Mapping[str, Any]],
    ) -> tuple[RenderedCitation, ...]:
        if sentence.verdict == "refused":
            return ()
        out: list[RenderedCitation] = []
        for pid in sentence.passage_ids:
            window = by_id.get(pid)
            if window is None:
                continue
            inst = read.instruments.get(instrument_coordinate(window.coordinate))
            if inst is None:
                continue
            out.append(
                render_citation(pid, window.coordinate, inst, provisions.get(window.coordinate))
            )
        return tuple(out)

    def _answer_pit_limit(
        self,
        stream: _Stream,
        result: RouteResult,
        bound_coordinate: Coordinate,
        as_at: date,
        row: PitLimitRow,
    ) -> None:
        window = build_pit_window(row)
        sentence = render_pit_sentence(row, as_at)
        citation = render_pit_citation(row)
        version_dates: dict[Coordinate, str | None] = {row.si: row.valid_from.isoformat()}
        inst = self.store.instrument(bound_coordinate)
        if inst is not None:
            inst_coord = str(inst.get("coordinate") or instrument_coordinate(bound_coordinate))
            version_dates[inst_coord] = (
                v if isinstance(v := inst.get("version_date"), str) else None
            )
        stream.outcome.windows_total = 1
        stream.outcome.windows_sent = 1
        stream.outcome.selection = "pit_limits"
        stream(SourcesEvent(windows=(window,)))
        stream(SentenceEvent(sentence=sentence, citations=(citation,)))
        self._receipt(
            stream,
            result,
            mode="generated",
            version_dates=version_dates,
            passages={window.passage_id: window.coordinate},
            spans={},
            sentences=(sentence,),
            calls=(),
        )

    # ------------------------------------------------------------------ receipt

    def _receipt(
        self,
        stream: _Stream,
        result: RouteResult,
        *,
        mode: AnswerMode,
        version_dates: Mapping[Coordinate, str | None] | None = None,
        passages: Mapping[str, Coordinate] | None = None,
        spans: Mapping[Coordinate, tuple[int, int]] | None = None,
        sentences: tuple[SentenceOut, ...] = (),
        calls: tuple[ProviderCall, ...] = (),
    ) -> None:
        fact = AnswerFactObject(
            query_sha256=stream.request.query_sha256,
            route_status=result.status.value,
            coordinates=tuple(str(c) for c in result.coordinates),
            passages=dict(passages or {}),
            version_dates=dict(version_dates or {}),
            spans=dict(spans or {}),
            sentences=sentences,
            corpus_id=self.store.corpus_id,
            calls=calls,
            policy_hash=self.policy.policy_hash,
            mode=mode,
        )
        stream.outcome.mode = mode
        stream.outcome.fact = fact
        stream(ReceiptEvent(answer_id=fact.answer_id, fact=fact))
        stream.done()
