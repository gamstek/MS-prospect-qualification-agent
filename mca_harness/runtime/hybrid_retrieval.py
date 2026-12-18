"""Offline relevance signals for an already eligible original-read candidate pool."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from math import hypot, isfinite, log1p, sqrt
from typing import Protocol

_WORDS = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
_STOP_WORDS = frozenset(
    (
        "a",
        "an",
        "and",
        "are",
        "by",
        "for",
        "from",
        "in",
        "is",
        "of",
        "on",
        "or",
        "the",
        "to",
        "was",
        "were",
        "with",
    )
)
# Original-read pools are small. A low constant preserves distinctions at the top.
_RRF_K = 2

# Curated aliases of investigation fields. These matches do not establish facts or scope.
_CONCEPTS = {
    "author_affiliation": (
        r"作者单位|作者机构|署名单位|author affiliation|institutional affiliation"
    ),
    "material_preparation": r"材料制备|样品制备|制样|合成|sample preparation|synthesis|fabrication",
    "material_characterization": r"实物表征|物性测试|材料表征|微观结构分析|characteri[sz]ation",
    "principal_investigator": r"项目负责人|课题负责人|项目主持人|principal investigator|grant lead",
    "awarded_funding": r"资助金额|核定经费|批准金额|拨款额度|awarded funding|grant amount",
    "tender_documents": r"招标公告|采购文件|磋商文件|tender notice|solicitation documents?",
    "submission_deadline": r"投标截止|响应截止|截标日期|submission deadline|bid closing date",
    "project_approval": (
        r"立项批复|立项通知|获准建设|技改批复|project approval|authori[sz]ation to proceed"
    ),
    "export_interface": r"接口手册|数据导出|数据外送|export interface|data export",
    "on_premises": r"本地部署|内网部署|私有部署|on[- ]premises|on[- ]prem deployment",
    "operations_log": r"运行记录|运行台账|运行流水|上机日志|operating logs?|operation logs?",
    "sample_intake": r"送样记录|收样登记|样品接收单|sample intake|specimen receipt",
    "retest_log": r"复测记录|复测批|复验流水|retest logs?|repeat testing records?",
    "turnaround_time": r"周转时间|处理周期|放行等待|turnaround time|release wait",
    "installed_equipment": r"在用设备|设备台账|现役仪器|installed equipment|instrument register",
}
_ALIASES = {
    key: re.compile(rf"(?<![a-z0-9])(?:{pattern})(?![a-z0-9])")
    for key, pattern in _CONCEPTS.items()
}


class EmbeddingProvider(Protocol):
    def __call__(self, texts: Sequence[str], /) -> Sequence[Sequence[float]]:
        """Return one same-dimension dense vector per input, in input order."""
        ...


@dataclass(frozen=True)
class HybridScore:
    bm25: float
    text_cosine: float
    concept_cosine: float
    matched_concepts: tuple[str, ...]
    vector_similarity: float
    bm25_rank: int | None
    vector_rank: int | None
    rrf_score: float
    embedding_status: str
    embedding_cosine: float | None


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _terms(text: str) -> Counter[str]:
    terms: Counter[str] = Counter()
    for word in _WORDS.findall(text):
        if word[0].isascii():
            if word not in _STOP_WORDS:
                terms[word] += 1
        elif len(word) == 1:
            terms[word] += 1
        else:
            terms.update(word[index : index + 2] for index in range(len(word) - 1))
    return terms


def _bm25(query: Counter[str], documents: Sequence[Counter[str]]) -> list[float]:
    lengths = [sum(document.values()) for document in documents]
    average_length = sum(lengths) / len(documents)
    if not average_length or not query:
        return [0.0] * len(documents)
    weights = {}
    for term in query:
        frequency = sum(term in document for document in documents)
        weights[term] = log1p((len(documents) - frequency + 0.5) / (frequency + 0.5))
    scores = []
    for document, length in zip(documents, lengths):
        normalizer = 1.2 * (0.25 + 0.75 * length / average_length)
        scores.append(
            sum(
                weights[term] * document[term] * 2.2 / (document[term] + normalizer)
                for term in query
                if term in document
            )
        )
    return scores


def _text_cosine(query: Counter[str], document: Counter[str]) -> float:
    denominator = sqrt(query.total() * document.total())
    if not denominator:
        return 0.0
    return sum(sqrt(count * document[term]) for term, count in query.items()) / denominator


def _embedding_scores(
    texts: Sequence[str], embed: EmbeddingProvider | None
) -> tuple[str, list[float | None]]:
    if embed is None:
        return "offline", [None] * (len(texts) - 1)
    try:
        vectors = [tuple(map(float, vector)) for vector in embed(texts)]
        if len(vectors) != len(texts) or not vectors[0]:
            raise ValueError("embedding batch shape")
        if any(len(vector) != len(vectors[0]) for vector in vectors):
            raise ValueError("embedding dimension")
        unit_vectors = []
        for vector in vectors:
            norm = hypot(*vector)
            if not isfinite(norm) or not norm:
                raise ValueError("embedding norm")
            unit_vectors.append(tuple(value / norm for value in vector))
        query, *documents = unit_vectors
        return "provided", [
            min(1.0, max(-1.0, sum(left * right for left, right in zip(query, document))))
            for document in documents
        ]
    except Exception:  # noqa: BLE001 - providers can raise arbitrary exceptions.
        return "fallback_offline", [None] * (len(texts) - 1)


def _positive_ranks(scores: Sequence[float]) -> dict[float, int]:
    # Competition ranks give tied scores equal weight without rewarding zero overlap.
    return {
        score: rank
        for rank, score in reversed(list(enumerate(sorted(scores, reverse=True), start=1)))
        if score > 0
    }


def score_hybrid(
    query: str, documents: Sequence[str], *, embed: EmbeddingProvider | None = None
) -> list[HybridScore]:
    """Return one relevance record per document, preserving input order.

    Args:
        query: Evidence gap text, limited to 512 characters.
        documents: Titles and excerpts from one allowed candidate pool, each limited to 4096.
        embed: Optional batched embedding function. Receives the query then the documents.
            Exceptions and invalid vectors fall back to offline features for the whole batch.

    Returns:
        BM25 and vector ranks fused by RRF, scaled to [0, 1]. The offline vector rank
        uses the greater of half-weight character/word cosine and curated concept cosine.
        A supplied embedding can contribute a stronger cosine to the same vector rank.
    """
    if not documents:
        return []
    texts = (query[:512], *(document[:4096] for document in documents))
    normalized = [_normalize(text) for text in texts]
    terms = [_terms(text) for text in normalized]
    concepts = [
        {key for key, pattern in _ALIASES.items() if pattern.search(text)} for text in normalized
    ]
    status, embeddings = _embedding_scores(texts, embed if query.strip() else None)
    lexical = [round(score, 8) for score in _bm25(terms[0], terms[1:])]
    text_cosines = [_text_cosine(terms[0], document) for document in terms[1:]]
    matches = [tuple(sorted(concepts[0] & document)) for document in concepts[1:]]
    concept_cosines = [
        len(shared) / sqrt(len(concepts[0]) * len(document)) if shared else 0.0
        for shared, document in zip(matches, concepts[1:])
    ]
    vector = [
        round(max(0.5 * text, concept, embedding or 0.0), 8)
        for text, concept, embedding in zip(text_cosines, concept_cosines, embeddings)
    ]
    bm25_ranks, vector_ranks = _positive_ranks(lexical), _positive_ranks(vector)
    results = []
    for index, (bm25, similarity) in enumerate(zip(lexical, vector)):
        bm25_rank, vector_rank = bm25_ranks.get(bm25), vector_ranks.get(similarity)
        rrf = sum(1 / (_RRF_K + rank) for rank in (bm25_rank, vector_rank) if rank)
        results.append(
            HybridScore(
                bm25,
                text_cosines[index],
                concept_cosines[index],
                matches[index],
                similarity,
                bm25_rank,
                vector_rank,
                rrf * (_RRF_K + 1) / 2,
                status,
                embeddings[index],
            )
        )
    return results
