"""Document retrieval: hybrid search on both collections, fusion, reranking, wider context."""

import logging
import re
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from .config import get_settings
from .db import (
    count_passages,
    find_admin_documents_hybrid_search,
    find_similar_documents_hybrid_search,
    get_embedding,
    list_passage_ids,
    load_passages,
    reciprocal_rank_fusion,
)

logger = logging.getLogger(__name__)

RESULTS_PER_COLLECTION = 20
RERANK_CANDIDATES = 20
CONTEXT_DOCUMENTS = 10
# Passages per numbered source: a found passage with the one before and the one after it.
SOURCE_PASSAGES = 3
# Requested documents are sent whole up to this total, about 20 pages.
WHOLE_DOCUMENT_PASSAGES = 60
# Shorter file names ("a", "test") match unrelated questions.
MIN_NAME_CHARS = 5
# Reranker score (0-1) below which the best passage does not answer the question.
# shortcut: not calibrated on real data, tune it with testing/evaluate_retrieval.py.
MIN_EVIDENCE_SCORE = 0.3

_reranker_lock = threading.Lock()


@lru_cache(maxsize=1)
def _get_reranker():
    from sentence_transformers import CrossEncoder

    return CrossEncoder(get_settings().RERANKER_MODEL, max_length=512)


def search(query: str, user_id: str) -> list[dict]:
    """Search the user's documents and the admin documents for one query."""
    query_vector = get_embedding(query)
    with ThreadPoolExecutor(max_workers=2) as executor:
        user_future = executor.submit(
            find_similar_documents_hybrid_search, query_vector, query, user_id, RESULTS_PER_COLLECTION
        )
        admin_future = executor.submit(
            find_admin_documents_hybrid_search, query_vector, query, RESULTS_PER_COLLECTION
        )
        user_documents = [{**doc, "is_user_document": True} for doc in user_future.result()]
        return reciprocal_rank_fusion([user_documents, admin_future.result()], RERANK_CANDIDATES)


def rerank(query: str, documents: list[dict]) -> list[dict]:
    """Order documents by how well they answer the query and keep the best ones."""
    if not get_settings().RERANKER_MODEL or not documents:
        return documents[:CONTEXT_DOCUMENTS]
    # One model instance is shared by all requests; the lock also covers its first load.
    with _reranker_lock:
        scores = _get_reranker().predict(
            [(query, "\n".join(filter(None, [doc.get("title"), doc["content"]]))) for doc in documents]
        )
    ranked = sorted(
        ({**doc, "score": float(score)} for doc, score in zip(documents, scores, strict=True)),
        key=lambda doc: doc["score"],
        reverse=True,
    )
    return ranked[:CONTEXT_DOCUMENTS]


def has_enough_evidence(documents: list[dict]) -> bool:
    if not documents:
        return False
    # Without the reranker the score is a fused rank and says nothing about relevance.
    return not get_settings().RERANKER_MODEL or documents[0]["score"] >= MIN_EVIDENCE_SCORE


def retrieve(query: str, user_id: str) -> list[dict]:
    return rerank(query, search(query, user_id))


def retrieve_more(query: str, extra_queries: list[str], user_id: str) -> list[dict]:
    """Search again with other phrasings, then rank everything against the original query."""
    rankings = [search(text, user_id) for text in [query, *extra_queries]]
    return rerank(query, reciprocal_rank_fusion(rankings, RERANK_CANDIDATES))


_LATEST_FILE = re.compile(
    r"\b(?:tài liệu|văn bản|tệp|file)\s+(?:này|vừa|mới|của tôi)\b|\b(?:this|my)\s+(?:document|file)\b"
)


def _normalize(text: str) -> str:
    # macOS stores accents of file names decomposed (NFD), browsers send them composed.
    return re.sub(r"[\s_-]+", " ", unicodedata.normalize("NFC", text).casefold()).strip()


def _is_named(name: str, question: str) -> bool:
    stem = re.sub(r"\.(?:pdf|docx?|xls[xm]?|pptx?|html?|[ct]sv|txt|md|png|jpe?g|webp|bmp|tiff?)$", "", _normalize(name))
    return len(stem) >= MIN_NAME_CHARS and re.search(rf"(?<!\w){re.escape(stem)}(?!\w)", question) is not None


def find_mentioned_files(query: str, files: list[dict]) -> list[dict]:
    """Files the question is about: named in it, or "this document" for the latest upload."""
    question = _normalize(query)
    requested = [file for file in files if any(_is_named(name, question) for name in file["names"])]
    if not requested and _LATEST_FILE.search(question):
        requested = [file for file in files if file["is_own"]][:1]
    return requested


def select_whole_documents(requested: list[dict]) -> list[dict]:
    """The files short enough to be sent whole."""
    selected: list[dict] = []
    remaining = WHOLE_DOCUMENT_PASSAGES
    for file in requested:
        size = count_passages(file["source_file"], file["is_user_document"])
        if 0 < size <= remaining:
            selected.append(file)
            remaining -= size
    return selected


def _consecutive_runs(positions: set[int]) -> list[list[int]]:
    runs: list[list[int]] = []
    for position in sorted(positions):
        if runs and runs[-1][-1] == position - 1:
            runs[-1].append(position)
        else:
            runs.append([position])
    return runs


def _merge_passages(passages: list[dict], is_user_document: bool) -> dict:
    """Join neighbouring passages into one source the answer can cite."""
    first = passages[0]
    parts = [first["content"]]
    for previous, passage in zip(passages, passages[1:]):
        heading = passage.get("heading")
        if heading and heading != previous.get("heading"):
            parts.append(f"## {heading}")
        parts.append(passage["content"])
    pages = [passage["page"] for passage in passages if passage.get("page")]
    page = None
    if pages:
        page = pages[0] if pages[0] == pages[-1] else f"{pages[0]}-{pages[-1]}"
    return {**first, "content": "\n\n".join(parts), "page": page, "is_user_document": is_user_document}


def build_context(requested: list[dict], hits: list[dict]) -> list[dict]:
    """Sources for the answer: requested documents whole, then each hit with its neighbours."""
    origins = {
        item["source_file"]: bool(item.get("is_user_document"))
        for item in [*requested, *hits] if item.get("source_file")
    }
    passage_ids: dict[str, list] = {}
    for is_user_document in set(origins.values()):
        sources = [source for source, origin in origins.items() if origin == is_user_document]
        passage_ids.update(list_passage_ids(sources, is_user_document))

    runs = [(file["source_file"], list(range(len(passage_ids[file["source_file"]])))) for file in requested]
    whole = {file["source_file"] for file in requested}

    unplaced: list[dict] = []
    ranks: dict[str, dict[int, int]] = {}
    for rank, hit in enumerate(hits):
        source = hit.get("source_file")
        if source in whole:
            continue
        ids = [str(passage_id) for passage_id in passage_ids.get(source, [])]
        # A file without source_file, or re-indexed since the search: keep the passage as found.
        if str(hit["_id"]) not in ids:
            unplaced.append(hit)
            continue
        ranks.setdefault(source, {})[ids.index(str(hit["_id"]))] = rank

    ranked_runs: list[tuple[int, str, list[int]]] = []
    for source, positions in ranks.items():
        window = {near for position in positions for near in (position - 1, position, position + 1)}
        for run in _consecutive_runs(window & set(range(len(passage_ids[source])))):
            ranked_runs.append((min(positions[p] for p in run if p in positions), source, run))
    runs += [(source, run) for _, source, run in sorted(ranked_runs)]

    groups = [
        (source, [passage_ids[source][p] for p in run[start:start + SOURCE_PASSAGES]])
        for source, run in runs
        for start in range(0, len(run), SOURCE_PASSAGES)
    ]
    passages: dict = {}
    for is_user_document in {origins[source] for source, _ in groups}:
        wanted = [pid for source, ids in groups if origins[source] == is_user_document for pid in ids]
        passages.update(load_passages(wanted, is_user_document))

    context = []
    for source, ids in groups:
        found = [passages[passage_id] for passage_id in ids if passage_id in passages]
        if found:
            context.append({**_merge_passages(found, origins[source]), "is_requested": source in whole})
    return context + unplaced
