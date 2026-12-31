import json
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

logger = logging.getLogger(__name__)

router = APIRouter()

# Shown when an answer has no [n] citation.
UNCITED_SOURCES = 5


# ── Pydantic request / response models ──────────────────────────────────────

class ChatRequest(BaseModel):
    message: str
    user_id: Optional[str] = None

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