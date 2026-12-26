import json
import os
import time
import logging
import hashlib
import re
import uuid
from typing import Iterator, Optional

from fastapi import APIRouter, BackgroundTasks, Request, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from langchain_core.messages import AIMessageChunk, HumanMessage

from .agent import AgentState, summarize_history
from .memory import MemoryManager
from .db import get_embedding, find_admin_documents_hybrid_search, find_similar_documents_hybrid_search

logger = logging.getLogger(__name__)

router = APIRouter()

# Shown when an answer has no [n] citation.
UNCITED_SOURCES = 5


# ── Pydantic request / response models ──────────────────────────────────────

class ChatRequest(BaseModel):
    message: str
    user_id: Optional[str] = None

class SearchRequest(BaseModel):
    user_id: Optional[str] = None
    query: str = ""
    limit: int = 10
    search_type: str = "hybrid"  # "hybrid" | "vector"

class AdminSearchRequest(BaseModel):
    user_id: Optional[str] = None
    query: str
    limit: int = 10

class PreferencesRequest(BaseModel):
    pass  # arbitrary JSON; handled via Request body

class PerformanceTestRequest(BaseModel):
    search_query: str = "test performance query"
    user_id: str = "test_user"

class DebugToolsRequest(BaseModel):
    search_query: str = "test query"
    user_id: str = "test_user"


# ── Helpers ──────────────────────────────────────────────────────────────────

def generate_user_id(request: Request) -> str:
    user_agent = request.headers.get("user-agent", "")
    ip_address = request.client.host if request.client else "unknown"
    identifier_string = f"{ip_address}:{user_agent}"
    user_id = hashlib.md5(identifier_string.encode()).hexdigest()[:16]
    return f"user_{user_id}"


def _get_agent_graph():
    """Import lazily to avoid circular imports at module load time."""
    from . import get_agent_graph
    return get_agent_graph()


# ── Routes ───────────────────────────────────────────────────────────────────

@router.get("/health")
def health_check():
    health_status = {"status": "ok", "message": "API is running"}
    try:
        memory_manager = MemoryManager.from_app_config()
        health_status["redis"] = memory_manager.health_check()
    except Exception as e:
        health_status["redis"] = {"status": "unhealthy", "error": str(e)}
        health_status["status"] = "degraded"
    return health_status


def _initial_state(query: str, user_id: str) -> AgentState:
    return {
        "input": query,
        "user_id": user_id,
        "messages": [HumanMessage(content=query)],
        "memory_manager": None,
        "short_term_memory": None,
        "user_preferences": None,
        "conversation_summaries": None,
        "conversation_id": None,
        "needs_retrieval": None,
        "query_type": None,
        "search_query": None,
        "documents": None,
        "has_tables": None,
    }


def _prepare_chat(body: ChatRequest, request: Request):
    """Validate the request; return the graph, its input and the request id."""
    if not body.message.strip():
        raise HTTPException(status_code=400, detail="Empty query not allowed")
    graph = _get_agent_graph()
    if graph is None:
        raise HTTPException(status_code=503, detail="Agent graph not initialised yet")
    user_id = body.user_id or generate_user_id(request)
    return graph, _initial_state(body.message, user_id), uuid.uuid4().hex[:8]


def _shown_sources(answer: str, documents: list[dict]) -> list[tuple[int, dict]]:
    """Sources the answer cites; the best ones when it cites none."""
    numbered = list(enumerate(documents, start=1))
    cited = {int(number) for number in re.findall(r"\[(\d+)\]", answer)}
    return [item for item in numbered if item[0] in cited] or numbered[:UNCITED_SOURCES]


def _chat_payload(final_state: AgentState, request_id: str, start_time: float) -> dict:
    answer = final_state["messages"][-1].content
    return {
        "request_id": request_id,
        "user_id": final_state["user_id"],
        "response": answer,
        "sources": [
            {
                "number": number,
                "title": doc.get("title") or "",
                "page": doc.get("page"),
                "content": doc["content"],
            }
            for number, doc in _shown_sources(answer, final_state.get("documents") or [])
        ],
        "success": True,
        "memory_stats": {
            "short_term_messages": len(final_state.get("short_term_memory") or []),
            "user_preferences_loaded": bool(final_state.get("user_preferences")),
            "conversation_summaries": len(final_state.get("conversation_summaries") or []),
        },
        "timing": {"total_seconds": round(time.time() - start_time, 3)},
    }


def _chat_error_payload(error: Exception, request_id: str, start_time: float) -> dict:
    return {
        "request_id": request_id,
        "error": f"Lỗi thực thi agent: {type(error).__name__}. Xem log (ID: {request_id}).",
        "success": False,
        "timing": {"total_seconds": round(time.time() - start_time, 3)},
    }


def _summarize_if_due(final_state: AgentState) -> None:
    memory_manager = final_state.get("memory_manager")
    if memory_manager and memory_manager.is_summary_due(final_state["user_id"]):
        summarize_history(memory_manager, final_state["user_id"])


@router.post("/chat")
def chat(body: ChatRequest, request: Request, background_tasks: BackgroundTasks):
    start_time = time.time()
    graph, initial_state, request_id = _prepare_chat(body, request)
    try:
        final_state = graph.invoke(initial_state)
    except Exception as error:
        logger.error(f"Request {request_id}: Error invoking LangGraph: {error}", exc_info=True)
        return JSONResponse(status_code=500, content=_chat_error_payload(error, request_id, start_time))

    background_tasks.add_task(_summarize_if_due, final_state)
    return _chat_payload(final_state, request_id, start_time)


@router.post("/chat/stream")
def chat_stream(body: ChatRequest, request: Request, background_tasks: BackgroundTasks):
    """Same as /chat, as one JSON object per line: "step" and "token" events, then "done" or "error"."""
    start_time = time.time()
    graph, initial_state, request_id = _prepare_chat(body, request)
    final_state: dict = {}

    def events() -> Iterator[str]:
        try:
            for mode, item in graph.stream(initial_state, stream_mode=["custom", "messages", "values"]):
                if mode == "values":
                    final_state.update(item)
                    continue
                if mode == "custom":
                    yield json.dumps({"type": "step", "step": item}) + "\n"
                    continue
                message, metadata = item
                is_answer = metadata["langgraph_node"] in ("agent", "direct_response")
                if is_answer and isinstance(message, AIMessageChunk) and message.content:
                    yield json.dumps({"type": "token", "text": message.content}, ensure_ascii=False) + "\n"
            payload = {"type": "done", **_chat_payload(final_state, request_id, start_time)}
        except Exception as error:
            logger.error(f"Request {request_id}: Error streaming LangGraph: {error}", exc_info=True)
            final_state.clear()
            payload = {"type": "error", **_chat_error_payload(error, request_id, start_time)}
        yield json.dumps(payload, ensure_ascii=False) + "\n"

    # Runs once the whole answer has been sent.
    background_tasks.add_task(_summarize_if_due, final_state)
    return StreamingResponse(events(), media_type="application/x-ndjson")


@router.get("/memory/{user_id}")
def get_user_memory(user_id: str):
    try:
        memory_manager = MemoryManager.from_app_config()
        short_term_messages = memory_manager.load_short_term_memory(user_id)
        summaries = memory_manager.get_conversation_summaries(user_id, limit=10)
        preferences = memory_manager.get_user_preferences(user_id)
        memory_types = memory_manager.get_all_long_term_memory_types(user_id)

        return {
            "user_id": user_id,
            "short_term_memory": {
                "message_count": len(short_term_messages),
                "messages": [
                    {
                        "type": msg.__class__.__name__,
                        "content": msg.content[:100] + "..." if len(msg.content) > 100 else msg.content,
                    }
                    for msg in short_term_messages
                ],
            },
            "conversation_summaries": summaries,
            "user_preferences": preferences,
            "long_term_memory_types": memory_types,
            "success": True,
        }
    except Exception as e:
        logger.error(f"Error retrieving memory for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to retrieve memory: {str(e)}")


@router.delete("/memory/{user_id}")
def clear_user_memory(user_id: str, type: str = "all"):
    try:
        memory_manager = MemoryManager.from_app_config()
        if type == "all":
            memory_manager.clear_short_term_memory(user_id)
            for mem_type in memory_manager.get_all_long_term_memory_types(user_id):
                memory_manager.delete_long_term_memory(user_id, mem_type)
            return {"message": f"All memory cleared for user {user_id}", "success": True}
        elif type == "short_term":
            success = memory_manager.clear_short_term_memory(user_id)
            return {"message": f"Short-term memory cleared for user {user_id}", "success": success}
        else:
            success = memory_manager.delete_long_term_memory(user_id, type)
            return {"message": f"Memory type '{type}' cleared for user {user_id}", "success": success}
    except Exception as e:
        logger.error(f"Error clearing memory for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to clear memory: {str(e)}")


@router.post("/preferences/{user_id}")
async def save_user_preferences(user_id: str, request: Request):
    try:
        data = await request.json()
        if not data:
            raise HTTPException(status_code=400, detail="No preferences data provided")
        memory_manager = MemoryManager.from_app_config()
        success = memory_manager.save_user_preferences(user_id, data)
        return {"message": f"Preferences saved for user {user_id}", "success": success}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error saving preferences for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to save preferences: {str(e)}")


@router.post("/search/user-documents")
def search_user_documents(body: SearchRequest, request: Request):
    try:
        user_id = body.user_id or generate_user_id(request)
        search_query = body.query
        limit = body.limit
        search_type = body.search_type

        logger.info(f"Searching documents for user_id: {user_id}, query: '{search_query}'")

        if search_query:
            results = find_similar_documents_hybrid_search(
                query_vector=get_embedding(search_query),
                search_query=search_query,
                uploader_username=user_id,
                limit=limit,
            )
        else:
            from .db import get_db
            db = get_db()
            collection = db["user_documents_chunking"]
            results = list(
                collection.find(
                    {"uploader_username": user_id},
                    {"_id": 1, "content": 1, "uploader_username": 1},
                ).limit(limit)
            )

        return {
            "user_id": user_id,
            "search_query": search_query,
            "search_type": search_type,
            "results_count": len(results),
            "results": results,
            "success": True,
        }
    except Exception as e:
        logger.error(f"Error searching user documents: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to search documents: {str(e)}")


@router.post("/search/admin-documents")
def search_admin_documents(body: AdminSearchRequest, request: Request):
    try:
        user_id = body.user_id or generate_user_id(request)
        search_query = body.query
        limit = body.limit

        logger.info(f"Searching admin documents for user_id: {user_id}, query: '{search_query}'")

        results = find_admin_documents_hybrid_search(get_embedding(search_query), search_query, limit)

        return {
            "user_id": user_id,
            "search_query": search_query,
            "results_count": len(results),
            "results": results,
            "success": True,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error searching admin documents: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to search admin documents: {str(e)}")


@router.post("/test/performance")
def test_performance(body: PerformanceTestRequest):
    try:
        from .tools import find_document_from_user, find_document_from_admin, find_documents_parallel

        search_query = body.search_query
        user_id = body.user_id
        results = {"query": search_query, "user_id": user_id, "timestamp": time.time()}

        # Sequential
        try:
            seq_start = time.time()
            user_start = time.time()
            user_docs = find_document_from_user.invoke({"search_query": search_query, "uploader_username": user_id})
            user_time = time.time() - user_start
            adm_start = time.time()
            admin_docs = find_document_from_admin.invoke({"search_query": search_query, "uploader_username": user_id})
            adm_time = time.time() - adm_start
            results["sequential"] = {
                "user_docs_count": len(user_docs),
                "admin_docs_count": len(admin_docs),
                "user_docs_time": round(user_time, 3),
                "admin_docs_time": round(adm_time, 3),
                "total_time": round(time.time() - seq_start, 3),
                "success": True,
            }
        except Exception as e:
            results["sequential"] = {"error": str(e), "success": False}

        # Parallel
        try:
            par_start = time.time()
            parallel_docs = find_documents_parallel.invoke({"search_query": search_query, "uploader_username": user_id})
            results["parallel"] = {
                "user_docs_count": len(parallel_docs.get("user_documents", [])),
                "admin_docs_count": len(parallel_docs.get("admin_documents", [])),
                "total_time": round(time.time() - par_start, 3),
                "success": True,
            }
        except Exception as e:
            results["parallel"] = {"error": str(e), "success": False}

        if results.get("sequential", {}).get("success") and results.get("parallel", {}).get("success"):
            s = results["sequential"]["total_time"]
            p = results["parallel"]["total_time"]
            improvement = ((s - p) / s) * 100 if s else 0
            results["comparison"] = {
                "improvement_percent": round(improvement, 1),
                "speedup_factor": round(s / p, 2) if p else 0,
                "time_saved_seconds": round(s - p, 3),
                "recommendation": "Parallel execution is faster" if improvement > 0 else "Sequential is faster",
            }

        return {"performance_test": results, "success": True}

    except Exception as e:
        logger.error(f"Error in performance test: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/debug/tools")
def debug_tools(body: DebugToolsRequest):
    try:
        from .tools import find_document_from_user, find_document_from_admin
        from .db import get_embedding

        search_query = body.search_query
        user_id = body.user_id
        results = {}

        try:
            embedding = get_embedding(search_query)
            results["embedding"] = {"success": True, "length": len(embedding) if embedding else 0}
        except Exception as e:
            results["embedding"] = {"error": str(e)}

        try:
            user_docs = find_document_from_user.invoke({"search_query": search_query, "uploader_username": user_id})
            results["user_documents"] = {"success": True, "count": len(user_docs), "documents": user_docs[:2]}
        except Exception as e:
            results["user_documents"] = {"error": str(e)}

        try:
            admin_docs = find_document_from_admin.invoke({"search_query": search_query, "uploader_username": user_id})
            results["admin_documents"] = {"success": True, "count": len(admin_docs), "documents": admin_docs[:2]}
        except Exception as e:
            results["admin_documents"] = {"error": str(e)}

        return {"query": search_query, "user_id": user_id, "results": results, "success": True}

    except Exception as e:
        logger.error(f"Error in debug_tools: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ── ACE Playbook Integration Routes ─────────────────────────────────────────

class SavePlaybookRequest(BaseModel):
    playbook: str
    user_id: Optional[str] = None
    reset_to_default: Optional[bool] = False

class AceFeedbackRequest(BaseModel):
    query: str
    context: str
    response: str
    rating: str
    correct_answer: Optional[str] = None
    user_id: Optional[str] = None

@router.get("/ace/playbook")
def get_ace_playbook(user_id: Optional[str] = None):
    """Retrieve the current playbook raw text and parsed JSON for the specific user."""
    try:
        from .ace_integration import ACEIntegration
        user_id = user_id or "default_user"
        playbook_str, was_created = ACEIntegration.load_playbook(user_id, return_status=True)
        parsed = ACEIntegration.parse_playbook_to_json(playbook_str)
        return {
            "success": True,
            "playbook": playbook_str,
            "bullets": parsed,
            "ace_available": ACEIntegration.ACE_AVAILABLE,
            "was_created": was_created
        }
    except Exception as e:
        logger.error(f"Error getting ACE playbook: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/ace/playbook")
def save_ace_playbook(body: SavePlaybookRequest):
    """Save the raw playbook text and rebuild the RAE index for the specific user."""
    try:
        from .ace_integration import ACEIntegration
        from .prompts import DEFAULT_PLAYBOOK_CONTENT
        user_id = body.user_id or "default_user"
        content_to_save = body.playbook
        if body.reset_to_default:
            content_to_save = DEFAULT_PLAYBOOK_CONTENT.strip()
        
        success = ACEIntegration.save_playbook(user_id, content_to_save)
        if success:
            return {
                "success": True,
                "message": "Playbook reset to default successfully" if body.reset_to_default else "Playbook saved successfully",
                "playbook": content_to_save
            }
        else:
            raise HTTPException(status_code=500, detail="Failed to save playbook")
    except Exception as e:
        logger.error(f"Error saving ACE playbook: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/ace/feedback")
def submit_ace_feedback(body: AceFeedbackRequest):
    """Submit rating or correction for an answer to trigger real-time reflection and curation for the specific user."""
    try:
        from .ace_integration import ACEIntegration
        user_id = body.user_id or "default_user"
        logger.info(f"Received ACE feedback for user {user_id}: rating={body.rating}, query='{body.query[:50]}...'")
        result = ACEIntegration.reflect_and_curate_feedback(
            user_id=user_id,
            query=body.query,
            context=body.context,
            response=body.response,
            rating=body.rating,
            correct_answer=body.correct_answer
        )
        return result
    except Exception as e:
        logger.error(f"Error submitting ACE feedback: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))