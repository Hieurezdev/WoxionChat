"""BGE-M3 embeddings, for indexing (SemanticChunking) and for searching (agenticRAG).

Both sides must prepare the text in the same way, otherwise search quality drops without any error.
"""
from threading import Lock
from typing import Any

EMBEDDING_MODEL = "BAAI/bge-m3"
BATCH_SIZE = 50

_model: Any | None = None
_model_lock = Lock()


def _get_model() -> Any:
    global _model
    with _model_lock:
        if _model is None:
            try:
                from sentence_transformers import SentenceTransformer  # pyright: ignore[reportMissingImports]
            except ImportError as exc:
                raise RuntimeError("BGE-M3 yêu cầu cài đặt package 'sentence-transformers'.") from exc
            import torch
            # Utilize MPS on macOS for faster encoding if available
            device = "mps" if torch.backends.mps.is_available() else "cpu"
            _model = SentenceTransformer(EMBEDDING_MODEL, device=device)
        return _model


def embed_texts(texts: list[str]) -> list[list[float]]:
    """One normalized vector (1024 numbers) per text."""
    return _get_model().encode(
        [f"task: sentence similarity | query: {text.strip()}" for text in texts],
        batch_size=BATCH_SIZE,
        normalize_embeddings=True,
        convert_to_numpy=True,
    ).tolist()
