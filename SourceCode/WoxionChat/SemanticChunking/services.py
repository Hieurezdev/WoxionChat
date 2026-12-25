import asyncio
import re
import logging
import time
from dataclasses import dataclass
from threading import Lock
from typing import List, Any
from dotenv import load_dotenv

from .models import AdminDocumentChunking, UserDocumentChunking

load_dotenv()

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = "BAAI/bge-m3"
EMBEDDING_OUTPUT_DIMENSIONALITY = 1024

_bge_model: Any | None = None
_bge_model_lock = Lock()


def _get_bge_model() -> Any:
    global _bge_model
    if _bge_model is None:
        with _bge_model_lock:
            if _bge_model is None:
                try:
                    from sentence_transformers import SentenceTransformer  # pyright: ignore[reportMissingImports]
                except ImportError as exc:
                    raise RuntimeError(
                        "BGE-M3 yêu cầu cài đặt package 'sentence-transformers'."
                    ) from exc
                import torch
                # Utilize MPS on macOS for faster encoding if available
                device = "mps" if torch.backends.mps.is_available() else "cpu"
                _bge_model = SentenceTransformer(EMBEDDING_MODEL, device=device)
    return _bge_model


# ---------------------------------------------------------------------------
# Embedding helpers
# ---------------------------------------------------------------------------

def _prepare_embedding_text(text: str, task: str) -> str:
    text = text.strip()
    return f"task: {task} | query: {text}"


async def get_embedding(
    text: str,
    task: str = "sentence similarity",
    model: str = EMBEDDING_MODEL,
) -> list[float]:
    prepared_text = _prepare_embedding_text(text, task)

    def _encode() -> list[float]:
        embedding = _get_bge_model().encode(
            prepared_text,
            normalize_embeddings=True,
            convert_to_numpy=True,
        )
        return embedding.tolist()

    try:
        return await asyncio.to_thread(_encode)
    except Exception as exc:
        raise Exception(f"Lỗi khi gọi BGE-M3 Embedding: {exc}") from exc


async def get_embeddings_batch(
    texts: List[str],
    task: str = "sentence similarity",
    model: str = EMBEDDING_MODEL,
    batch_size: int = 50
) -> List[List[float]]:
    """
    Get embeddings for a list of texts in batches using local BGE-M3 model.
    """
    if not texts:
        return []

    embeddings = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        prepared_batch = [_prepare_embedding_text(t, task) for t in batch]
        
        def _encode_batch() -> List[List[float]]:
            emb = _get_bge_model().encode(
                prepared_batch,
                normalize_embeddings=True,
                convert_to_numpy=True,
                batch_size=len(prepared_batch)
            )
            return emb.tolist()
            
        try:
            batch_emb = await asyncio.to_thread(_encode_batch)
            embeddings.extend(batch_emb)
        except Exception as exc:
            raise Exception(f"Lỗi khi gọi BGE-M3 Embedding Batch: {exc}") from exc
            
    return embeddings


# ---------------------------------------------------------------------------
# Structure-aware chunker
# ---------------------------------------------------------------------------

# Vietnamese averages ~3 characters per token, so a chunk plus the question
# stays inside the 512-token window of the reranker.
MAX_CHUNK_CHARS = 1200
# A new heading closes the current chunk only past this size, so short
# sections do not become many tiny chunks.
MIN_CHUNK_CHARS = 400

_PAGE_MARKER = re.compile(r"^#{1,2}\s*(?:Trang|Page)\s+(\d+)\s*(?:/\s*\d+)?\s*$", re.IGNORECASE)
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_TABLE_SEPARATOR = re.compile(r"^\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?$")
_NOISE = re.compile(
    r"^!\[img-\d+\.jpe?g\]\(img-\d+\.jpe?g\)$"  # image placeholders emitted by the OCR
    r"|^\d+(?:\.\d+)*\s+.+?\s+\.{3,}\s+\d+$"  # table-of-contents lines
    r"|^-{3,}$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Chunk:
    content: str
    heading: str
    page: int | None


def _split_long_text(text: str, max_chars: int) -> list[str]:
    """Split on sentences, then on words, so that no piece exceeds max_chars."""
    pieces: list[str] = []
    current = ""
    for sentence in re.split(r"(?<=[.?!;])\s+|\n", text):
        units = [sentence] if len(sentence) <= max_chars else sentence.split()
        for unit in units:
            while len(unit) > max_chars:
                if current:
                    pieces.append(current)
                    current = ""
                pieces.append(unit[:max_chars])
                unit = unit[max_chars:]
            if current and len(current) + 1 + len(unit) > max_chars:
                pieces.append(current)
                current = unit
            else:
                current = f"{current} {unit}".strip()
    if current:
        pieces.append(current)
    return pieces


def _split_table(rows: list[str], max_chars: int) -> list[str]:
    """Split a Markdown table by rows, repeating its header in every piece."""
    table = "\n".join(rows)
    if len(table) <= max_chars:
        return [table]
    has_header = len(rows) > 1 and _TABLE_SEPARATOR.match(rows[1]) is not None
    header = "\n".join(rows[:2]) + "\n" if has_header else ""
    if len(header) > max_chars // 2:
        return _split_long_text(table, max_chars)

    pieces: list[str] = []
    current: list[str] = []
    size = len(header)
    for row in rows[2:] if has_header else rows:
        for part in _split_long_text(row, max_chars - len(header)) if len(header) + len(row) > max_chars else [row]:
            if current and size + len(part) + 1 > max_chars:
                pieces.append(header + "\n".join(current))
                current, size = [], len(header)
            current.append(part)
            size += len(part) + 1
    if current:
        pieces.append(header + "\n".join(current))
    return pieces


def split_markdown(markdown_text: str, max_chars: int = MAX_CHUNK_CHARS) -> list[Chunk]:
    """Split Markdown along headings, tables and paragraphs.

    "## Trang N" lines written by the OCR step set the page of the text that
    follows and are not part of any chunk.
    """
    chunks: list[Chunk] = []
    heading_path: list[tuple[int, str]] = []
    page: int | None = None
    parts: list[str] = []
    part_heading = ""
    part_page: int | None = None
    block: list[str] = []
    in_fence = False

    def flush_chunk() -> None:
        nonlocal parts
        if parts:
            chunks.append(Chunk("\n\n".join(parts), part_heading, part_page))
            parts = []

    def add_part(text: str) -> None:
        nonlocal part_heading, part_page
        if parts and sum(len(p) + 2 for p in parts) + len(text) > max_chars:
            flush_chunk()
        if not parts:
            part_heading = " > ".join(title for _, title in heading_path)
            part_page = page
        parts.append(text)

    def flush_block() -> None:
        nonlocal block
        if not block:
            return
        is_table = all(line.startswith("|") for line in block)
        text = "\n".join(block)
        if is_table:
            pieces = _split_table(block, max_chars)
        elif len(text) <= max_chars:
            pieces = [text]
        else:
            pieces = _split_long_text(text, max_chars)
        for piece in pieces:
            add_part(piece)
        block = []

    for raw_line in markdown_text.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()

        if stripped.startswith("```"):
            in_fence = not in_fence
            block.append(line)
            continue
        if in_fence:
            block.append(line)
            continue

        page_marker = _PAGE_MARKER.match(stripped)
        if page_marker:
            # A chunk never spans two pages, so that its page can be cited.
            flush_block()
            flush_chunk()
            page = int(page_marker.group(1))
            continue
        if not stripped or _NOISE.match(stripped):
            flush_block()
            continue

        heading = _HEADING.match(stripped)
        if heading:
            flush_block()
            level, title = len(heading.group(1)), heading.group(2)
            heading_path = [(lv, t) for lv, t in heading_path if lv < level] + [(level, title)]
            if sum(len(p) for p in parts) >= MIN_CHUNK_CHARS:
                flush_chunk()
            elif parts:
                add_part(title)
            continue

        # A table that directly follows a paragraph is a block of its own.
        if block and block[-1].startswith("|") != stripped.startswith("|"):
            flush_block()
        block.append(stripped if stripped.startswith("|") else line)

    flush_block()
    flush_chunk()
    return chunks


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def chunk_model_for_role(role: str) -> type[AdminDocumentChunking] | type[UserDocumentChunking]:
    return AdminDocumentChunking if role == "admin" else UserDocumentChunking


async def index_document(
    markdown_text: str,
    source_file: str,
    title: str,
    uploader_username: str,
    role: str,
) -> int:
    """Chunk and embed a document, replace its stored chunks, return their number."""
    start_time = time.time()
    chunks = split_markdown(markdown_text)
    if not chunks:
        raise ValueError(f"Tài liệu '{title}' không có nội dung để lập chỉ mục.")

    # The title and heading give the embedding the context a lone passage lacks.
    # The task must equal the one used for queries in agenticRAG/db.py.
    embeddings = await get_embeddings_batch(
        ["\n".join(filter(None, [title, chunk.heading, chunk.content])) for chunk in chunks],
        task="sentence similarity",
    )

    model = chunk_model_for_role(role)
    documents = [
        model(
            source_file=source_file,
            title=title,
            heading=chunk.heading,
            page=chunk.page,
            content=chunk.content,
            uploader_username=uploader_username,
            embedding=embedding,
        )
        for chunk, embedding in zip(chunks, embeddings, strict=True)
    ]
    # Insert before deleting: a failed insert must not lose the searchable copy.
    old_ids = [doc.id for doc in model.objects(source_file=source_file).only("id")]
    model.objects.insert(documents)
    model.objects(id__in=old_ids).delete()

    logger.info(
        "Document indexed",
        extra={"source_file": source_file, "chunks": len(documents), "seconds": round(time.time() - start_time, 3)},
    )
    return len(documents)
