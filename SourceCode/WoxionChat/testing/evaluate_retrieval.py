"""Measure the real retrieval pipeline on real questions.

Usage: python -m testing.evaluate_retrieval questions.jsonl

One JSON object per line, "source_file" being the id of the uploaded file that
holds the answer (last part of its details page URL):
{"question": "...", "user_id": "username", "source_file": "..."}
"""

import json
import os
import statistics
import sys
import time
from types import SimpleNamespace

from agenticRAG.config import load_environment
from agenticRAG.db import init_db
from agenticRAG.retrieval import CONTEXT_DOCUMENTS, rerank, search


def rank_of(source_file: str, documents: list[dict]) -> int | None:
    """1-based position of the first passage of the expected file."""
    return next((i for i, doc in enumerate(documents, start=1) if doc.get("source_file") == source_file), None)


def summarize(ranks: list[int | None]) -> str:
    recall = sum(rank is not None for rank in ranks) / len(ranks)
    mrr = sum(1 / rank for rank in ranks if rank) / len(ranks)
    return f"recall {recall:.3f}  MRR {mrr:.3f}"


def main(path: str) -> None:
    load_environment()
    init_db(SimpleNamespace(config={"MONGO_CONNECTION_STRING": os.environ.get("MONGO_CONNECTION_STRING")}))
    with open(path, encoding="utf-8") as file:
        cases = [json.loads(line) for line in file if line.strip()]
    if not cases:
        sys.exit(f"No questions in {path}")

    # Load the models first so that the timings show normal requests.
    rerank(cases[0]["question"], search(cases[0]["question"], cases[0]["user_id"]))

    searched, reranked, seconds = [], [], []
    for case in cases:
        start = time.perf_counter()
        candidates = search(case["question"], case["user_id"])
        best = rerank(case["question"], candidates)
        seconds.append(time.perf_counter() - start)
        searched.append(rank_of(case["source_file"], candidates[:10]))
        reranked.append(rank_of(case["source_file"], best))
        print(f"{reranked[-1] or 'miss':>5}  score {best[0]['score'] if best else 0:.3f}  {case['question']}")

    print(f"\n{len(cases)} questions")
    print(f"search, top 10:  {summarize(searched)}")
    print(f"reranked, top {CONTEXT_DOCUMENTS}: {summarize(reranked)}")
    print(f"median time:     {statistics.median(seconds):.2f}s")


if __name__ == "__main__":
    main(sys.argv[1])
