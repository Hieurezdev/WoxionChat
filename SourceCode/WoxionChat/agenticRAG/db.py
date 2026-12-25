import os
import logging
import gridfs
import pymongo
from bson import ObjectId
from google import genai
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import hashlib
from functools import lru_cache

# Configure logging
logger = logging.getLogger(__name__)

# Simple in-memory cache for embeddings
_embedding_cache = {}
_cache_lock = threading.Lock()

# Lazy genai client
_genai_client: genai.Client | None = None

def _get_genai_client() -> genai.Client:
    """Returns a lazily initialised google-genai Client."""
    global _genai_client
    if _genai_client is None:
        api_key = os.environ.get('GOOGLE_API_KEY') or os.environ.get('google_api_key')
        _genai_client = genai.Client(api_key=api_key)
    return _genai_client

def safe_log_info(message: str):
    """Safely log info messages with Unicode characters."""
    try:
        logger.info(message)
    except UnicodeEncodeError:
        safe_message = message.encode('ascii', 'replace').decode('ascii')
        logger.info(f"[UNICODE_SAFE] {safe_message}")

def safe_log_warning(message: str):
    """Safely log warning messages with Unicode characters."""
    try:
        logger.warning(message)
    except UnicodeEncodeError:
        safe_message = message.encode('ascii', 'replace').decode('ascii')
        logger.warning(f"[UNICODE_SAFE] {safe_message}")

def safe_log_error(message: str, exc_info=None):
    """Safely log error messages with Unicode characters."""
    try:
        logger.error(message, exc_info=exc_info)
    except UnicodeEncodeError:
        safe_message = message.encode('ascii', 'replace').decode('ascii')
        logger.error(f"[UNICODE_SAFE] {safe_message}", exc_info=exc_info)

db_client = None

def init_db(app):
    """Initialize database connection."""
    global db_client
    mongo_url = app.config.get("MONGO_CONNECTION_STRING")
    if not mongo_url:
        raise ValueError("MONGO_CONNECTION_STRING not found in Flask config")
    
    try:
        client = pymongo.MongoClient(
            mongo_url,
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
            socketTimeoutMS=5000,
            retryWrites=True,
            retryReads=True
        )
        client.admin.command('ping')
        # Must be the database Django writes the chunks to (see WoxionChat/settings.py).
        db_name = os.environ.get('MONGODB_ATLAS_DB', 'local-bot')
        db_client = client.get_database(db_name)
        safe_log_info(f"Connected to MongoDB and database '{db_name}' is selected.")
    except Exception as e:
        safe_log_error(f"Failed to connect to MongoDB: {e}")
        raise

def get_db():
    """Returns the database client instance."""
    if db_client is None:
        raise RuntimeError("Database is not initialized. Call init_db() first.")
    return db_client

_bge_model = None
_bge_model_lock = threading.Lock()

def _get_bge_model():
    global _bge_model
    if _bge_model is None:
        with _bge_model_lock:
            if _bge_model is None:
                try:
                    from sentence_transformers import SentenceTransformer
                    import torch
                    # Utilize MPS on macOS for faster encoding if available
                    device = "mps" if torch.backends.mps.is_available() else "cpu"
                    _bge_model = SentenceTransformer("BAAI/bge-m3", device=device)
                except ImportError as exc:
                    safe_log_error("Failed to import sentence-transformers for BGE-M3")
                    raise RuntimeError("BGE-M3 requires 'sentence-transformers' package.") from exc
    return _bge_model

def _get_bge_embedding(text: str) -> list[float]:
    prepared_text = f"task: sentence similarity | query: {text.strip()}"
    model_instance = _get_bge_model()
    embedding = model_instance.encode(
        prepared_text,
        normalize_embeddings=True,
        convert_to_numpy=True,
    )
    # Return full 1024 dimensions
    return embedding.tolist()

def get_embedding(text, model='BAAI/bge-m3'):
    """Get embeddings for text using BGE-M3 with caching."""
    # Create cache key
    cache_key = hashlib.md5(f"{text}:{model}".encode()).hexdigest()
    
    # Check cache first
    with _cache_lock:
        if cache_key in _embedding_cache:
            return _embedding_cache[cache_key]
    
    try:
        start_time = time.time()
        embedding = _get_bge_embedding(text)
        
        # Cache the result
        with _cache_lock:
            _embedding_cache[cache_key] = embedding
            # Keep cache size reasonable (max 200 items)
            if len(_embedding_cache) > 200:
                keys_to_remove = list(_embedding_cache.keys())[:40]
                for key in keys_to_remove:
                    del _embedding_cache[key]
        
        embedding_time = time.time() - start_time
        safe_log_info(f"Generated BGE-M3 embedding in {embedding_time:.3f}s for: {text[:50]}...")
        return embedding
    except Exception as e:
        safe_log_error(f"Error getting BGE-M3 embedding: {e}", exc_info=True)
        raise

def get_embedding_batch(texts, model='BAAI/bge-m3'):
    """Get embeddings for multiple texts efficiently in batches using BGE-M3."""
    results = [None] * len(texts)
    uncached_texts = []
    uncached_indices = []
    
    # Check cache for all texts
    with _cache_lock:
        for i, text in enumerate(texts):
            cache_key = hashlib.md5(f"{text}:{model}".encode()).hexdigest()
            if cache_key in _embedding_cache:
                results[i] = _embedding_cache[cache_key]
            else:
                uncached_texts.append(text)
                uncached_indices.append(i)
    
    # Generate embeddings for uncached texts
    if uncached_texts:
        try:
            start_time = time.time()
            prepared_texts = [f"task: sentence similarity | query: {t.strip()}" for t in uncached_texts]
            
            # Batch encoding is significantly faster than ThreadPoolExecutor on single sentence loops
            embeddings = _get_bge_model().encode(
                prepared_texts,
                batch_size=32,
                normalize_embeddings=True,
                convert_to_numpy=True,
                show_progress_bar=False
            )
            
            with _cache_lock:
                for idx, emb in zip(uncached_indices, embeddings):
                    emb_list = emb.tolist()
                    results[idx] = emb_list
                    cache_key = hashlib.md5(f"{texts[idx]}:{model}".encode()).hexdigest()
                    _embedding_cache[cache_key] = emb_list
            
            batch_time = time.time() - start_time
            safe_log_info(f"Generated {len(uncached_texts)} embeddings in batch in {batch_time:.3f}s")
            
        except Exception as e:
            safe_log_error(f"Error in batch embedding generation: {e}", exc_info=True)
    
    return results

USER_COLLECTION = "user_documents_chunking"
ADMIN_COLLECTION = "admin_documents_chunking"
FILES_COLLECTION = "uploaded_files"

# Atlas recommends scanning at least 20 candidates per returned result.
_CANDIDATES_PER_RESULT = 20
# Standard Reciprocal Rank Fusion constant: damps the advantage of the very first ranks.
_RRF_K = 60

_RESULT_FIELDS = {
    "content": 1,
    "uploader_username": 1,
    "source_file": 1,
    "title": 1,
    "heading": 1,
    "page": 1,
}


def reciprocal_rank_fusion(rankings: list[list[dict]], limit: int) -> list[dict]:
    """Merge ranked lists by rank only, so vector and keyword scores never mix."""
    documents: dict[str, dict] = {}
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, doc in enumerate(ranking, start=1):
            doc_id = str(doc["_id"])
            documents.setdefault(doc_id, doc)
            scores[doc_id] = scores.get(doc_id, 0.0) + 1 / (_RRF_K + rank)
    best = sorted(scores, key=lambda doc_id: scores[doc_id], reverse=True)[:limit]
    return [{**documents[doc_id], "_id": doc_id, "score": scores[doc_id]} for doc_id in best]


def _vector_search(
    collection_name: str, index: str, query_vector: list[float], limit: int, uploader_username: str | None
) -> list[dict]:
    search: dict = {
        "index": index,
        "path": "embedding",
        "queryVector": query_vector,
        "limit": limit,
        "numCandidates": limit * _CANDIDATES_PER_RESULT,
    }
    if uploader_username is not None:
        search["filter"] = {"uploader_username": {"$eq": uploader_username}}
    return list(get_db()[collection_name].aggregate([{"$vectorSearch": search}, {"$project": _RESULT_FIELDS}]))


def _text_search(
    collection_name: str, index: str, search_query: str, limit: int, uploader_username: str | None
) -> list[dict]:
    compound: dict = {"must": [{"text": {"query": search_query, "path": "content"}}]}
    pipeline: list[dict] = [{"$search": {"index": index, "compound": compound}}]
    if uploader_username is not None:
        compound["filter"] = [{"text": {"query": uploader_username, "path": "uploader_username"}}]
        # Atlas tokenises the name ("a-b" also matches "a-c"), so enforce the owner exactly.
        pipeline.append({"$match": {"uploader_username": uploader_username}})
    pipeline += [{"$limit": limit}, {"$project": _RESULT_FIELDS}]
    return list(get_db()[collection_name].aggregate(pipeline))


def _hybrid_search(
    collection_name: str,
    vector_index: str,
    text_index: str,
    query_vector: list[float],
    search_query: str,
    limit: int,
    uploader_username: str | None,
) -> list[dict]:
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(_vector_search, collection_name, vector_index, query_vector, limit, uploader_username),
            executor.submit(_text_search, collection_name, text_index, search_query, limit, uploader_username),
        ]
    errors = [error for future in futures if (error := future.exception())]
    for error in errors:
        safe_log_error(f"Search on {collection_name} failed: {error}")
    # One working index still gives an answer; with none, "no document found" would be a lie.
    if len(errors) == len(futures):
        raise errors[0]
    return reciprocal_rank_fusion([future.result() for future in futures if not future.exception()], limit)


def find_similar_documents_hybrid_search(
    query_vector: list[float], search_query: str, uploader_username: str, limit: int = 10
) -> list[dict]:
    """Hybrid search over the documents of one user."""
    return _hybrid_search(
        USER_COLLECTION, "vector_search_on_users", "text_search_on_users",
        query_vector, search_query, limit, uploader_username,
    )


def find_admin_documents_hybrid_search(
    query_vector: list[float], search_query: str, limit: int = 10
) -> list[dict]:
    """Hybrid search over the shared admin documents."""
    return _hybrid_search(
        ADMIN_COLLECTION, "vector_search_admin", "text_search_admin",
        query_vector, search_query, limit, None,
    )


def _chunk_collection(is_user_document: bool):
    return get_db()[USER_COLLECTION if is_user_document else ADMIN_COLLECTION]


def list_readable_files(username: str) -> list[dict]:
    """Files the user may read, newest first: their own and the shared admin documents."""
    shared = set(_chunk_collection(False).distinct("source_file"))
    shared_ids = [ObjectId(source_file) for source_file in shared if ObjectId.is_valid(source_file)]
    files = get_db()[FILES_COLLECTION].find(
        {"$or": [{"uploader_username": username}, {"_id": {"$in": shared_ids}}]},
        {"title": 1, "original_filename": 1, "uploader_username": 1, "uploaded_at": 1},
    ).sort("uploaded_at", -1)
    return [
        {
            "source_file": str(file["_id"]),
            "names": [name for name in (file.get("title"), file.get("original_filename")) if name],
            "filename": file.get("original_filename") or "",
            "uploaded_at": file.get("uploaded_at"),
            "is_own": file.get("uploader_username") == username,
            "is_user_document": str(file["_id"]) not in shared,
        }
        for file in files
    ]


def read_file(source_file: str) -> bytes:
    """Content of an uploaded file. The caller checks that the user may read it."""
    file = get_db()[FILES_COLLECTION].find_one({"_id": ObjectId(source_file)}, {"file": 1})
    if file is None:
        raise FileNotFoundError(f"Uploaded file {source_file} no longer exists")
    return gridfs.GridFS(get_db()).get(file["file"]).read()


def count_passages(source_file: str, is_user_document: bool) -> int:
    return _chunk_collection(is_user_document).count_documents({"source_file": source_file})


def list_passage_ids(source_files: list[str], is_user_document: bool) -> dict[str, list[ObjectId]]:
    """Passage ids of each file in reading order."""
    # shortcut: relies on ids growing in insertion order (one insert per file, see index_document);
    # store a position on the chunk if files are ever indexed by several processes.
    rows = _chunk_collection(is_user_document).find(
        {"source_file": {"$in": source_files}}, {"source_file": 1}
    ).sort([("source_file", 1), ("_id", 1)])
    ids: dict[str, list[ObjectId]] = {source_file: [] for source_file in source_files}
    for row in rows:
        ids[row["source_file"]].append(row["_id"])
    return ids


def load_passages(passage_ids: list[ObjectId], is_user_document: bool) -> dict[ObjectId, dict]:
    rows = _chunk_collection(is_user_document).find({"_id": {"$in": passage_ids}}, _RESULT_FIELDS)
    return {row["_id"]: row for row in rows}
