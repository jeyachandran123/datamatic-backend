"""
Chat API — the primary user-facing interface.

Endpoints:
  POST /api/v1/chat/message          → single request/response
  POST /api/v1/chat/stream           → server-sent events (SSE) streaming
  GET  /api/v1/chat/conversations    → list conversations
  GET  /api/v1/chat/conversations/{id}/messages → message history
  POST /api/v1/chat/conversations    → create new conversation
"""

from __future__ import annotations

import time
import uuid
from typing import AsyncGenerator, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.orchestrator import AgentOrchestrator, get_orchestrator_dep
from app.agents.state import initial_state
from app.auth import get_current_user, require_developer
from app.ollama_client import ReasoningDelta
from app.config import get_settings as _get_settings

cfg = _get_settings()
from app.database import get_db
from app.db.models import User, Message, AgentExecution
from app.db.repositories import ConversationRepository, RepositoryRepo
from app.redis_client import get_session_messages, push_session_message
from app.shared.exceptions import ConversationNotFoundError, RepositoryNotFoundError
from app.shared.schemas import (
    ChatRequest,
    ChatResponse,
    ConversationOut,
    MessageDocumentOut,
    MessageImageOut,
    MessageOut,
    SourceImageOut,
    WebSourceOut,
)
from app.vision.service import get_vision_service
from app.vision.image_storage import ALLOWED_MIME_TYPES, MAX_IMAGE_SIZE, get_image_storage
from app.vision.schemas import ImageAttachment
from app.db.models import MessageImage as MessageImageModel
from app.db.models import MessageDocument as MessageDocumentModel
from app.documents.service import get_document_service
from app.documents.schemas import DocumentAttachment
from app.documents.extractor import DocumentExtractionError, is_supported_document
from app.documents.storage import DocumentStorageError, get_document_storage
from app.skills.chat import (
    capabilities_sse,
    done_extras,
    record_skill_usage,
    select_skills,
    skills_enabled,
)
from app.plugins.chat import (
    capabilities_sse as plugin_capabilities_sse,
    done_extras as plugin_done_extras,
    gather_plugin_context,
    prompt_section as plugin_prompt_section,
    record_plugin_usage,
)
from app.plugins.service import PluginContext
from app.skills.router import SkillSelection

router = APIRouter(prefix="/chat", tags=["Chat"])


class CreateConversationRequest(BaseModel):
    repo_id: Optional[str] = None
    title: str = Field(default="New Conversation", max_length=255)


@router.post("/conversations", response_model=ConversationOut)
async def create_conversation(
    req: CreateConversationRequest,
    current_user: User = Depends(require_developer),
    db: AsyncSession = Depends(get_db),
) -> ConversationOut:
    """Create a new conversation, optionally linked to a repository."""
    conv_repo = ConversationRepository(db)
    repo_repo = RepositoryRepo(db)

    # Validate repo access if provided
    if req.repo_id:
        repo = await repo_repo.get_by_id(req.repo_id)
        if not repo:
            raise HTTPException(404, "Repository not found")
        has_access = await repo_repo.has_access(current_user.id, req.repo_id)
        if not has_access:
            raise HTTPException(403, "Access denied to repository")

    conv = await conv_repo.create(
        user_id=current_user.id,
        repo_id=req.repo_id,
        title=req.title,
    )

    return ConversationOut(
        id=conv.id,
        title=conv.title,
        repo_id=conv.repo_id,
        total_tokens=conv.total_tokens,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


@router.get("/conversations", response_model=dict)
async def list_conversations(
    limit: int = 15,
    offset: int = 0,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """List the current user's conversations with pagination."""
    conv_repo = ConversationRepository(db)
    convs, total = await conv_repo.list_for_user(current_user.id, limit=limit, offset=offset)
    return {
        "conversations": [
            {
                "id": c.id,
                "title": c.title,
                "repo_id": c.repo_id,
                "total_tokens": c.total_tokens,
                "is_pinned": c.is_pinned,
                "pin_order": c.pin_order,
                "created_at": c.created_at.isoformat(),
                "updated_at": c.updated_at.isoformat(),
            }
            for c in convs
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def _build_image_url(img: MessageImageModel) -> str:
    """Build the serving URL for a message image (relative to API prefix)."""
    return f"/chat/images/{img.id}"


def _build_document_url(doc: MessageDocumentModel) -> str:
    """Build the serving URL for a message document (relative to API prefix)."""
    return f"/chat/documents/{doc.id}"


def _message_to_out(m: Message) -> MessageOut:
    """Convert a Message ORM model to MessageOut with images and documents."""
    images = []
    if hasattr(m, 'images') and m.images:
        images = [
            MessageImageOut(
                id=img.id,
                filename=img.filename,
                mime_type=img.mime_type,
                size_bytes=img.size_bytes,
                width=img.width,
                height=img.height,
                url=_build_image_url(img),
            )
            for img in m.images
        ]
    documents = []
    if hasattr(m, 'documents') and m.documents:
        documents = [
            MessageDocumentOut(
                id=doc.id,
                filename=doc.filename,
                mime_type=doc.mime_type,
                size_bytes=doc.size_bytes,
                page_count=doc.page_count,
                char_count=doc.char_count,
                url=_build_document_url(doc),
            )
            for doc in m.documents
        ]
    # Sources are stored only for the few answers that searched the web, so this
    # is empty for almost every message and costs nothing to carry.
    from app.web_search.store import cards_of, images_of, query_of

    return MessageOut(
        id=m.id,
        conversation_id=m.conversation_id,
        role=m.role,
        content=m.content,
        agent_used=m.agent_used,
        tokens_used=m.tokens_used,
        images=images,
        documents=documents,
        sources=[WebSourceOut(**card) for card in cards_of(m)],
        source_images=[SourceImageOut(**img) for img in images_of(m)],
        search_query=query_of(m) or None,
        created_at=m.created_at,
    )


async def _ensure_document_context(db: AsyncSession, conversation_id: str) -> bool:
    """
    Check whether this conversation has uploaded documents.

    Fast path: Redis/memory context. Fallback: rebuild the context from
    message_documents rows in the DB (Redis TTL is 24h; DB is durable).
    """
    doc_service = get_document_service()
    if await doc_service.has_documents(conversation_id):
        return True

    from sqlalchemy import select as sql_select
    result = await db.execute(
        sql_select(MessageDocumentModel)
        .where(MessageDocumentModel.conversation_id == conversation_id)
        .order_by(MessageDocumentModel.created_at)
    )
    rows = list(result.scalars().all())
    if not rows:
        return False

    attachments = [
        DocumentAttachment(
            id=r.id,
            conversation_id=r.conversation_id,
            message_id=r.message_id,
            filename=r.filename,
            mime_type=r.mime_type,
            size_bytes=r.size_bytes,
            storage_path=r.storage_path,
            text_path=r.text_path,
            doc_hash=r.doc_hash,
            page_count=r.page_count,
            char_count=r.char_count,
            created_at=r.created_at,
        )
        for r in rows
    ]
    await doc_service.rehydrate(conversation_id, attachments)
    return True


@router.get("/images/{image_id}")
async def serve_image(
    image_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Serve a stored image by ID (from local disk or cloud storage)."""
    from fastapi.responses import Response
    from sqlalchemy import select as sql_select

    result = await db.execute(
        sql_select(MessageImageModel).where(MessageImageModel.id == image_id)
    )
    img = result.scalar_one_or_none()
    if not img:
        raise HTTPException(404, "Image not found")

    # Verify user owns the conversation
    conv_repo = ConversationRepository(db)
    conv = await conv_repo.get_by_id(img.conversation_id)
    if not conv or conv.user_id != current_user.id:
        raise HTTPException(403, "Access denied")

    from app.vision.image_storage import ImageStorageError
    try:
        data = await get_image_storage().get_bytes_by_key(img.storage_path)
    except ImageStorageError:
        raise HTTPException(404, "Image file not found")

    return Response(content=data, media_type=img.mime_type)


@router.get("/documents/{document_id}")
async def serve_document(
    document_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Serve (download) a stored document by ID (from local disk or cloud storage)."""
    from fastapi.responses import Response
    from sqlalchemy import select as sql_select

    result = await db.execute(
        sql_select(MessageDocumentModel).where(MessageDocumentModel.id == document_id)
    )
    doc = result.scalar_one_or_none()
    if not doc:
        raise HTTPException(404, "Document not found")

    # Verify user owns the conversation
    conv_repo = ConversationRepository(db)
    conv = await conv_repo.get_by_id(doc.conversation_id)
    if not conv or conv.user_id != current_user.id:
        raise HTTPException(403, "Access denied")

    try:
        data = await get_document_storage().get_bytes(doc.storage_path)
    except DocumentStorageError:
        raise HTTPException(404, "Document file not found")

    return Response(
        content=data,
        media_type=doc.mime_type,
        headers={"Content-Disposition": f'attachment; filename="{doc.filename}"'},
    )


@router.get("/conversations/{conversation_id}/messages", response_model=list[MessageOut])
async def get_messages(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[MessageOut]:
    """Get message history for a conversation."""
    conv_repo = ConversationRepository(db)
    conv = await conv_repo.get_by_id(conversation_id)

    if not conv:
        raise HTTPException(404, "Conversation not found")
    if conv.user_id != current_user.id:
        raise HTTPException(403, "Access denied")

    out = [_message_to_out(m) for m in conv.messages]
    if skills_enabled():
        try:
            from app.skills.repository import SkillRepository
            caps = await SkillRepository(db).capabilities_for_messages([m.id for m in out])
            for m in out:
                m.capabilities = [
                    {"kind": c.kind, "ref": c.ref, "label": c.label} for c in caps.get(m.id, [])
                ]
        except Exception as e:
            from loguru import logger
            logger.warning(f"Loading message capabilities failed (non-blocking): {e}")
    return out


@router.post("/message", response_model=ChatResponse)
async def send_message(
    req: ChatRequest,   
    request: Request,
    current_user: User = Depends(require_developer),
    db: AsyncSession = Depends(get_db),
    orchestrator: AgentOrchestrator = Depends(get_orchestrator_dep),  # injected via app state
) -> ChatResponse:
    """
    Send a message and receive a complete response.
    For streaming, use POST /chat/stream instead.
    """
    start = time.monotonic()
    request_id = getattr(request.state, "request_id", str(uuid.uuid4()))

    conv_repo = ConversationRepository(db)

    # Get or create conversation
    if req.conversation_id:
        conv = await conv_repo.get_by_id(req.conversation_id)
        if not conv or conv.user_id != current_user.id:
            raise HTTPException(404, "Conversation not found")
    else:
        conv = await conv_repo.create(
            user_id=current_user.id,
            repo_id=req.repo_id,
        )

    # Save user message
    user_msg = await conv_repo.add_message(
        conversation_id=conv.id,
        role="user",
        content=req.message,
    )

    # Load session memory from Redis
    session_messages = await get_session_messages(current_user.id, conv.id)

    # Skills: explicit /slug or automatic selection (no-op when disabled)
    selection = await select_skills(
        db, user_id=current_user.id, org_id=current_user.org_id,
        message=req.message, agent_mode=req.agent_mode, history=session_messages,
        picked=req.skills,
    )

    # Plugins: data from connected accounts, when the message asks for it
    plugin_ctx = await gather_plugin_context(db, user_id=current_user.id, message=selection.message)

    # Build initial agent state
    state = initial_state(
        user_message=selection.message,
        conversation_id=conv.id,
        user_id=current_user.id,
        org_id=current_user.org_id,
        request_id=request_id,
        repo_id=req.repo_id or conv.repo_id,
        agent_mode=req.agent_mode,
        thinking=req.thinking,
        active_skills=selection.skills,
        plugin_context=plugin_prompt_section(plugin_ctx),
    )
    state["session_messages"] = session_messages

    # Run the agent
    orch = orchestrator
    result_state = await orch.run(state)

    final_response = result_state.get("final_response", "")
    tokens_used = result_state.get("tokens_used", 0)
    context_chunks = result_state.get("context_chunks_used", 0)
    latency_ms = int((time.monotonic() - start) * 1000)
    clarification_asked = result_state.get("should_clarify", False)
    rewritten_query_used = bool(
        result_state.get("rewritten_query", "") != selection.message
    )

    # Build trace dict for debug mode
    trace_data = None
    if cfg.app_debug:
        intel_trace = result_state.get("intelligence_trace")
        if intel_trace:
            try:
                from dataclasses import asdict
                trace_data = asdict(intel_trace)
            except Exception:
                trace_data = {"request_id": getattr(intel_trace, "request_id", "")}

    # Save assistant message
    assistant_msg = await conv_repo.add_message(
        conversation_id=conv.id,
        role="assistant",
        content=final_response,
        agent_used="coding_agent",
        tokens_used=tokens_used,
        latency_ms=latency_ms,
    )

    # Record agent execution
    await conv_repo.record_agent_execution(
        message_id=assistant_msg.id,
        agent_name="coding_agent",
        status="completed",
        output_tokens=tokens_used,
        duration_ms=latency_ms,
    )

    # Update session memory in Redis
    await push_session_message(current_user.id, conv.id, "user", req.message)
    await push_session_message(current_user.id, conv.id, "assistant", final_response)

    await record_skill_usage(db, selection.refs, message_id=assistant_msg.id)
    await record_plugin_usage(db, plugin_ctx.refs, message_id=assistant_msg.id)

    return ChatResponse(
        conversation_id=conv.id,
        message_id=assistant_msg.id,
        content=final_response,
        agent_used="coding_agent",
        tokens_used=tokens_used,
        latency_ms=latency_ms,
        context_chunks_used=context_chunks,
        trace=trace_data,
        clarification_asked=clarification_asked,
        rewritten_query_used=rewritten_query_used,
        skills=selection.refs,
    )


async def _stream_document_response(
    request: Request,
    db: AsyncSession,
    conv_repo: ConversationRepository,
    conv_id: str,
    user_id: str,
    org_id: str,
    message: str,
    repo_id: Optional[str],
    agent_mode: str,
    request_id: str,
    session_messages: list[dict],
    selection: Optional[SkillSelection] = None,
) -> StreamingResponse:
    """
    Stream a document-grounded answer via SSE.

    Mirrors the vision pipeline: run the intelligence engine for the base
    system prompt, then stream the LLM answer with extracted document text
    injected into the prompt. Persists the assistant message afterwards.
    """
    import json

    doc_service = get_document_service()
    raw_message = message
    selection = selection or SkillSelection(message=message)
    message = selection.message

    # Reuse the intelligence engine for the base system prompt (non-blocking)
    system_prompt = ""
    try:
        state = initial_state(
            user_message=message,
            conversation_id=conv_id,
            user_id=user_id,
            org_id=org_id,
            request_id=request_id,
            repo_id=repo_id,
            agent_mode=agent_mode,
            active_skills=selection.skills,
        )
        state["session_messages"] = session_messages
        from app.intelligence.engine import get_engine
        engine_result = await get_engine().prepare(state)
        if not engine_result.is_blocked:
            system_prompt = engine_result.system_prompt
    except Exception as e:
        from loguru import logger
        logger.warning(f"Intelligence engine failed for documents (non-blocking): {e}")

    async def document_event_generator() -> AsyncGenerator[str, None]:
        full_response = ""
        start = time.monotonic()
        try:
            if capabilities_frame := capabilities_sse(selection):
                yield capabilities_frame
            async for chunk in doc_service.chat_stream(
                message=message,
                conversation_id=conv_id,
                system_prompt=system_prompt,
                session_messages=session_messages,
                agent_mode=agent_mode,
            ):
                if not chunk:
                    continue
                full_response += chunk
                yield f"data: {json.dumps({'type': 'token', 'content': chunk})}\n\n"

            tokens_used = len(full_response) // 4
            latency_ms = int((time.monotonic() - start) * 1000)

            assistant_msg = await conv_repo.add_message(
                conversation_id=conv_id, role="assistant",
                content=full_response, agent_used="document_agent",
                tokens_used=tokens_used, latency_ms=latency_ms,
            )
            await db.commit()
            await record_skill_usage(db, selection.refs, message_id=assistant_msg.id)

            await push_session_message(user_id, conv_id, "user", raw_message)
            await push_session_message(user_id, conv_id, "assistant", full_response)

            yield f"data: {json.dumps({'type': 'done', 'conversation_id': conv_id, 'message_id': assistant_msg.id, 'tokens_used': tokens_used, 'latency_ms': latency_ms, **done_extras(selection)})}\n\n"

        except Exception as e:
            from loguru import logger
            logger.exception(f"Document stream error: {e}")
            try:
                await db.rollback()
            except Exception:
                pass
            yield f"data: {json.dumps({'type': 'error', 'message': str(e), 'conversation_id': conv_id})}\n\n"

    return StreamingResponse(
        document_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "X-Request-ID": request_id,
            "Connection": "keep-alive",
        },
    )


def _cognitive_chunks(text: str, size: int = 40):
    for i in range(0, len(text), size):
        yield text[i:i + size]


def _stream_cognitive_response(
    *, db, conv_repo, conv_id, user_id, message, request_id, delib,
    agent_mode: str = "auto", thinking: Optional[bool] = None,
    web_events: Optional[AsyncGenerator[dict, None]] = None,
    selection: Optional[SkillSelection] = None,
    plugin_message: Optional[str] = None,
) -> StreamingResponse:
    """Stream a brain-governed reply token-by-token (TRUE streaming), then persist it.

    The Executive safety gate (in ``delib``) already decided authorize-vs-escalate. If
    escalated, we stream the short hold message; otherwise we stream the answer straight
    from Ollama's ``chat_stream`` so tokens appear progressively (not all at once). The
    'done' frame carries brain metadata additively — the existing frontend is unchanged.

    Active skills are appended to the brain's system prompt, below its own rules.
    A held turn never reaches the model, so it reports no skills.

    `plugin_message` (the user's message) asks for connected-account data, if any is
    wanted, fetched inside the stream so its progress isn't a blank screen. It is
    appended to the system prompt as read-only data, below every rule.
    """
    import json
    import time

    if selection is None or delib.escalated:
        selection = SkillSelection(message=message)
    system_prompt = delib.system_prompt
    if selection.skills:
        from app.skills.prompt import render_skills_section

        system_prompt += "\n\n" + render_skills_section(selection.skills)

    async def event_generator() -> AsyncGenerator[str, None]:
        start = time.monotonic()
        full = ""
        sources: list = []
        web_images: list = []
        web_query = ""
        try:
            if capabilities_frame := capabilities_sse(selection):
                yield capabilities_frame
            plugin_ctx = PluginContext()
            plugin_section = ""
            if plugin_message is not None and not delib.escalated:
                plugin_ctx = await gather_plugin_context(db, user_id=user_id, message=plugin_message)
                if plugin_frame := plugin_capabilities_sse(plugin_ctx):
                    yield plugin_frame
                if section := plugin_prompt_section(plugin_ctx):
                    plugin_section = "\n\n" + section
            history = delib.history
            # ── The web, when this turn needs it ─────────────────────────────
            # The search runs here rather than before the response starts, so
            # its progress reaches the user while it happens instead of
            # showing an empty screen for the seconds it takes.
            if web_events is not None:
                from app.web_search.context import with_outcome

                async for event in web_events:
                    if event.get("type") == "_sources":
                        outcome = event["outcome"]
                        if outcome.sources:
                            sources = outcome.sources
                            web_images = outcome.images
                            web_query = outcome.queries[0] if outcome.queries else ""
                        # Not only when something was found: a blocked request,
                        # or pictures asked for and none found, still decides
                        # what the reply must say.
                        if outcome.matters_to_the_reply:
                            history = with_outcome(history, outcome)
                        continue
                    yield f"data: {json.dumps(event)}\n\n"

            if delib.escalated:
                for chunk in _cognitive_chunks(delib.hold_message or "Held for review."):
                    full += chunk
                    yield f"data: {json.dumps({'type': 'token', 'content': chunk})}\n\n"
            else:
                from app.llm import profile_for_mode
                from app.ollama_client import get_ollama_client

                client = get_ollama_client()
                async for chunk in client.chat_stream(
                    delib.user_prompt, system_prompt=system_prompt + plugin_section, model=delib.model,
                    profile=profile_for_mode(agent_mode), thinking=thinking,
                    include_reasoning=True, history=history,
                ):
                    if not chunk:
                        continue
                    if isinstance(chunk, ReasoningDelta):
                        yield f"data: {json.dumps({'type': 'reasoning', 'content': str(chunk)})}\n\n"
                        continue
                    full += chunk
                    yield f"data: {json.dumps({'type': 'token', 'content': chunk})}\n\n"

            from app.web_search.store import WEB_SEARCH_AGENT, save_sources

            tokens_used = max(1, len(full) // 4)
            latency_ms = int((time.monotonic() - start) * 1000)
            assistant_msg = await conv_repo.add_message(
                conversation_id=conv_id, role="assistant", content=full,
                # This marker is what tells the next turn a follow-up belongs
                # to a searched conversation.
                agent_used=WEB_SEARCH_AGENT if sources else "cognitive_os",
                tokens_used=tokens_used, latency_ms=latency_ms,
            )
            if sources:
                await save_sources(
                    db, assistant_msg.id, sources, images=web_images, query=web_query,
                )
            await db.commit()
            await record_skill_usage(db, selection.refs, message_id=assistant_msg.id)
            await record_plugin_usage(db, plugin_ctx.refs, message_id=assistant_msg.id)
            await push_session_message(user_id, conv_id, "user", message)
            await push_session_message(user_id, conv_id, "assistant", full)
            done = {
                "type": "done", "conversation_id": conv_id, "message_id": assistant_msg.id,
                "tokens_used": tokens_used, "latency_ms": latency_ms,
                # Brain metadata (additive; classic clients ignore unknown fields).
                "brain": True, "decision": delib.decision, "authorized": delib.authorized,
                "escalated": delib.escalated, "confidence": delib.confidence, "intent": delib.intent,
                **done_extras(selection),
                **plugin_done_extras(plugin_ctx),
            }
            yield f"data: {json.dumps(done)}\n\n"
        except Exception as e:  # noqa: BLE001
            from loguru import logger
            logger.exception(f"Cognitive stream error: {e}")
            try:
                await db.rollback()
            except Exception:
                pass
            yield f"data: {json.dumps({'type': 'error', 'message': str(e), 'conversation_id': conv_id})}\n\n"

    return StreamingResponse(
        event_generator(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no",
                 "X-Request-ID": request_id, "Connection": "keep-alive"},
    )


async def _maybe_stream_file_response(
    *, db: AsyncSession, conv_repo: ConversationRepository, conv_id: str,
    user: User, message: str, request_id: str,
) -> Optional[StreamingResponse]:
    """Hand the turn to the file flow when it asks for a file, or about a sheet.

    Returns None for everything else and the chat carries on exactly as before.
    A decision that fails for any reason is also None: making files is an
    addition to chat and must never be the reason a reply is lost.
    """
    import json
    import time as _time

    from loguru import logger

    from app.chat_artifacts.service import ChatFileService, session_text

    try:
        # Attachment text lives in a 24h cache; rebuild it for older chats so
        # "make a PDF of this document" still has the document to work from.
        await _ensure_document_context(db, conv_id)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Document context not rebuilt for a file request: {e}")

    service = ChatFileService(db)
    try:
        plan = await service.decide(conversation_id=conv_id, message=message)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"File-request decision failed; answering as chat: {e}")
        return None
    if plan is None:
        return None

    async def events() -> AsyncGenerator[str, None]:
        start = _time.monotonic()
        content, agent_used = "", "file_artifact"
        try:
            async for ev in service.run(
                plan, conversation_id=conv_id, user_id=user.id,
                org_id=user.org_id, message=message,
            ):
                if ev.get("type") == "_final":
                    content, agent_used = ev["content"], ev["agent_used"]
                    continue
                yield f"data: {json.dumps(ev)}\n\n"

            latency_ms = int((_time.monotonic() - start) * 1000)
            assistant_msg = await conv_repo.add_message(
                conversation_id=conv_id, role="assistant", content=content,
                agent_used=agent_used, tokens_used=max(1, len(content) // 4),
                latency_ms=latency_ms,
            )
            await db.commit()
            await push_session_message(user.id, conv_id, "user", message)
            await push_session_message(
                user.id, conv_id, "assistant", session_text(content, agent_used),
            )
            done = {"type": "done", "conversation_id": conv_id,
                    "message_id": assistant_msg.id, "tokens_used": 0,
                    "latency_ms": latency_ms}
            yield f"data: {json.dumps(done)}\n\n"
        except Exception as e:  # noqa: BLE001 - the stream must end with a verdict
            logger.exception(f"File request failed: {e}")
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            err = {"type": "error", "conversation_id": conv_id,
                   "message": "I could not create that file. Please try again."}
            yield f"data: {json.dumps(err)}\n\n"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no",
                 "X-Request-ID": request_id, "Connection": "keep-alive"},
    )


async def _web_events(req, session_messages, db, conversation_id):
    """The search for this turn, or None when it cannot or should not run.

    Returns the generator unstarted: the route runs it inside the response so
    its progress is visible, and building it here costs nothing if the gate
    turns out to reject the message.
    """
    from app.web_search.service import WebSearchService, web_search_available
    from app.web_search.store import last_answer_searched

    if not web_search_available():
        return None
    forced = bool(getattr(req, "web_search", False))
    history = [
        f"{m.get('role', 'user')}: {(m.get('content') or '')[:300]}"
        for m in (session_messages or [])[-6:]
    ]
    # A follow-up to a searched answer searches too, so "is there any reddit
    # post about him" is answered from Reddit rather than from memory.
    after_search = await last_answer_searched(db, conversation_id)
    return WebSearchService().run(
        req.message, history=history, forced=forced, after_search=after_search,
    )


def _announces_turn(endpoint):
    """Open the stream with the saved turn: its conversation and user message.

    The client shows the user's message before the server has saved it, under
    a temporary id. Without this, a reply the user stops never delivers the
    real one — so editing or retrying that message afterwards acted on the
    temporary id, left the saved message in place, and the prompt appeared
    twice; in a brand-new chat, the conversation itself was never learned.

    ``functools.wraps`` keeps the endpoint's signature, so FastAPI still sees
    every Form, File and Depends parameter.
    """
    import functools
    import json

    @functools.wraps(endpoint)
    async def wrapper(*args, **kwargs):
        response = await endpoint(*args, **kwargs)
        request = kwargs.get("request")
        turn = getattr(getattr(request, "state", None), "chat_turn", None)
        if turn and isinstance(response, StreamingResponse):
            conversation_id, user_message_id = turn
            meta = {"type": "meta", "conversation_id": conversation_id,
                    "user_message_id": user_message_id}
            body = response.body_iterator

            async def announced():
                yield f"data: {json.dumps(meta)}\n\n"
                async for chunk in body:
                    yield chunk

            response.body_iterator = announced()
        return response

    return wrapper


@router.post("/stream")
@_announces_turn
async def stream_message(
    req: ChatRequest,
    request: Request,
    current_user: User = Depends(require_developer),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:  # noqa: C901 — complex but cohesive
    """
    Send a message and receive a streaming response via Server-Sent Events.

    Event format:
        data: {"type": "token", "content": "Hello"}
        data: {"type": "done", "conversation_id": "...", "tokens_used": 42}
        data: {"type": "error", "message": "..."}
    """
    import json

    request_id = getattr(request.state, "request_id", str(uuid.uuid4()))
    conv_repo = ConversationRepository(db)

    # Get or create conversation BEFORE entering the generator
    # (generator runs outside the request context in some ASGI servers)
    if req.conversation_id:
        conv = await conv_repo.get_by_id(req.conversation_id)
        if not conv or conv.user_id != current_user.id:
            raise HTTPException(404, "Conversation not found")
    else:
        conv = await conv_repo.create(
            user_id=current_user.id,
            repo_id=req.repo_id,
        )
        await conv_repo.auto_generate_title(conv.id, req.message)

    user_msg = await conv_repo.add_message(conv.id, "user", req.message)
    await db.commit()
    request.state.chat_turn = (conv.id, user_msg.id)

    session_messages = await get_session_messages(current_user.id, conv.id)

    # ── Files: create one, or compute over an attached spreadsheet ───────────
    file_response = await _maybe_stream_file_response(
        db=db, conv_repo=conv_repo, conv_id=conv.id, user=current_user,
        message=req.message, request_id=request_id,
    )
    if file_response is not None:
        return file_response

    # Skills: explicit /slug or automatic selection (no-op when disabled)
    selection = await select_skills(
        db, user_id=current_user.id, org_id=current_user.org_id,
        message=req.message, agent_mode=req.agent_mode, history=session_messages,
        picked=req.skills,
    )

    # ── Document follow-up routing ────────────────────────────────────────────
    # If this conversation has uploaded documents (PDF/Word/text), answer with
    # the document pipeline so questions about the files keep working across
    # turns and page refreshes.
    if await _ensure_document_context(db, conv.id):
        return await _stream_document_response(
            request=request,
            db=db,
            conv_repo=conv_repo,
            conv_id=conv.id,
            user_id=current_user.id,
            org_id=current_user.org_id,
            message=req.message,
            repo_id=req.repo_id or conv.repo_id,
            agent_mode=req.agent_mode,
            request_id=request_id,
            session_messages=session_messages,
            selection=selection,
        )

    # ── Cognitive Operating System routing (flag-gated, brain-first with fallback) ──
    # When COGNITIVE_BRAIN_ENABLED is on, route the turn through the Cognitive OS. If the
    # brain has nothing usable (e.g. the LLM is unreachable) it returns None and we fall
    # through to the existing orchestrator — enabling the flag can never break chat.
    from app.cognitive_integration import cognitive_brain_enabled

    if cognitive_brain_enabled():
        from app.cognitive_integration.service import deliberate_turn

        # The brain sees the message with any /skill token stripped, as the
        # orchestrator path does; the skills themselves join its system prompt.
        delib = await deliberate_turn(
            selection.message, conversation_id=conv.id, user_id=current_user.id,
            org_id=current_user.org_id, history=session_messages,
        )
        if delib is not None:
            return _stream_cognitive_response(
                db=db, conv_repo=conv_repo, conv_id=conv.id, user_id=current_user.id,
                message=req.message, request_id=request_id, delib=delib,
                agent_mode=req.agent_mode, thinking=req.thinking, selection=selection,
                plugin_message=selection.message,
                web_events=await _web_events(req, session_messages, db, conv.id),
            )

    # Plugins: data from connected accounts, when the message asks for it
    plugin_ctx = await gather_plugin_context(db, user_id=current_user.id, message=selection.message)

    state = initial_state(
        user_message=selection.message,
        conversation_id=conv.id,
        user_id=current_user.id,
        org_id=current_user.org_id,
        request_id=request_id,
        repo_id=req.repo_id or conv.repo_id,
        agent_mode=req.agent_mode,
        thinking=req.thinking,
        active_skills=selection.skills,
        plugin_context=plugin_prompt_section(plugin_ctx),
    )
    state["session_messages"] = session_messages

    orch = request.app.state.orchestrator

    # Capture these for use inside the generator (avoid closure over mutable `conv`)
    conv_id = conv.id
    user_id = current_user.id

    async def event_generator() -> AsyncGenerator[str, None]:
        full_response = ""
        start = time.monotonic()
        try:
            if capabilities_frame := capabilities_sse(selection):
                yield capabilities_frame
            async for chunk in orch.stream(state):
                if not chunk:
                    continue
                if isinstance(chunk, ReasoningDelta):
                    # The model's thinking: its own event, never part of the
                    # saved answer or the session memory.
                    yield f"data: {json.dumps({'type': 'reasoning', 'content': str(chunk)})}\n\n"
                    continue
                full_response += chunk
                # Each SSE frame must end with double newline to be flushed immediately
                yield f"data: {json.dumps({'type': 'token', 'content': chunk})}\n\n"

            tokens_used = len(full_response) // 4
            latency_ms = int((time.monotonic() - start) * 1000)

            # Persist assistant message after streaming completes
            assistant_msg = await conv_repo.add_message(
                conversation_id=conv_id,
                role="assistant",
                content=full_response,
                agent_used="coding_agent",
                tokens_used=tokens_used,
                latency_ms=latency_ms,
            )
            await db.commit()
            await record_skill_usage(db, selection.refs, message_id=assistant_msg.id)
            await record_plugin_usage(db, plugin_ctx.refs, message_id=assistant_msg.id)

            await push_session_message(user_id, conv_id, "user", req.message)
            await push_session_message(user_id, conv_id, "assistant", full_response)

            yield f"data: {json.dumps({'type': 'done', 'conversation_id': conv_id, 'message_id': assistant_msg.id, 'tokens_used': tokens_used, 'latency_ms': latency_ms, **done_extras(selection), **plugin_done_extras(plugin_ctx)})}\n\n"

        except Exception as e:
            from loguru import logger
            logger.exception(f"Stream error: {e}")
            try:
                await db.rollback()
            except Exception:
                pass
            yield f"data: {json.dumps({'type': 'error', 'message': str(e), 'conversation_id': conv_id})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "X-Request-ID": request_id,
            "Connection": "keep-alive",
        },
    )


# ── Vision-enabled streaming endpoint (multipart/form-data) ──────────────────


@router.post("/stream/vision")
@_announces_turn
async def stream_vision_message(
    request: Request,
    message: str = Form(...),
    conversation_id: Optional[str] = Form(None),
    repo_id: Optional[str] = Form(None),
    agent_mode: str = Form("auto"),
    images: list[UploadFile] = File(default=[]),
    documents: list[UploadFile] = File(default=[]),
    current_user: User = Depends(require_developer),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """
    Vision/document-enabled streaming chat via multipart/form-data.

    Accepts images and/or documents (PDF, Word, text) alongside text.
    - Images present → vision model (with document context appended if any)
    - Documents only → document Q&A pipeline (text LLM + extracted text)
    - Neither, but conversation has prior images/documents → follow-up routing
    - Otherwise → standard text pipeline
    """
    import json

    request_id = getattr(request.state, "request_id", str(uuid.uuid4()))
    conv_repo = ConversationRepository(db)
    vision_service = get_vision_service()
    doc_service = get_document_service()

    # Validate and read uploaded images
    image_bytes_list: list[bytes] = []
    for img in images:
        if img.content_type not in ALLOWED_MIME_TYPES:
            raise HTTPException(400, f"Unsupported image type: {img.content_type}")
        data = await img.read()
        if len(data) > MAX_IMAGE_SIZE:
            raise HTTPException(400, f"Image too large: {img.filename}")
        image_bytes_list.append(data)

    # Validate and read uploaded documents
    max_doc_bytes = cfg.document_max_file_size_mb * 1024 * 1024
    if len(documents) > cfg.document_max_per_message:
        raise HTTPException(
            400, f"Too many documents: max {cfg.document_max_per_message} per message"
        )
    document_uploads: list[tuple[str, str, bytes]] = []  # (filename, mime, bytes)
    for doc in documents:
        filename = doc.filename or "document.txt"
        if not is_supported_document(filename):
            raise HTTPException(
                400,
                f"Unsupported document type: {filename}. "
                "Supported: PDF, Word (.docx), Excel (.xlsx), CSV and text files.",
            )
        data = await doc.read()
        if len(data) > max_doc_bytes:
            raise HTTPException(
                400,
                f"Document too large: {filename} (max {cfg.document_max_file_size_mb}MB)",
            )
        document_uploads.append(
            (filename, doc.content_type or "application/octet-stream", data)
        )

    # Get or create conversation
    if conversation_id:
        conv = await conv_repo.get_by_id(conversation_id)
        if not conv or conv.user_id != current_user.id:
            raise HTTPException(404, "Conversation not found")
    else:
        conv = await conv_repo.create(user_id=current_user.id, repo_id=repo_id)
        await conv_repo.auto_generate_title(conv.id, message)

    # Store uploaded images in vision context AND persist metadata to DB
    stored_attachments: list[ImageAttachment] = []
    for i, (img, data) in enumerate(zip(images, image_bytes_list)):
        att = await vision_service.process_upload(
            file_bytes=data,
            filename=img.filename or f"image_{i}.png",
            mime_type=img.content_type or "image/png",
            conversation_id=conv.id,
        )
        stored_attachments.append(att)

    # Extract + store uploaded documents (before the user message is created,
    # so extraction failures return a clean 400 with no stray message)
    stored_docs: list[DocumentAttachment] = []
    for filename, mime_type, data in document_uploads:
        try:
            doc_att = await doc_service.process_upload(
                file_bytes=data,
                filename=filename,
                mime_type=mime_type,
                conversation_id=conv.id,
            )
        except (DocumentExtractionError, DocumentStorageError) as e:
            raise HTTPException(400, str(e))
        stored_docs.append(doc_att)

    user_msg = await conv_repo.add_message(conv.id, "user", message)
    await db.commit()
    request.state.chat_turn = (conv.id, user_msg.id)

    # Persist image metadata linked to the user message
    for att in stored_attachments:
        db_img = MessageImageModel(
            id=att.id,
            message_id=user_msg.id,
            conversation_id=conv.id,
            filename=att.filename,
            mime_type=att.mime_type,
            size_bytes=att.size_bytes,
            storage_path=att.storage_path,
            image_hash=att.image_hash,
            width=att.width,
            height=att.height,
        )
        db.add(db_img)
    if stored_attachments:
        await db.commit()

    # Persist document metadata linked to the user message
    for doc_att in stored_docs:
        db_doc = MessageDocumentModel(
            id=doc_att.id,
            message_id=user_msg.id,
            conversation_id=conv.id,
            filename=doc_att.filename,
            mime_type=doc_att.mime_type,
            size_bytes=doc_att.size_bytes,
            storage_path=doc_att.storage_path,
            text_path=doc_att.text_path,
            doc_hash=doc_att.doc_hash,
            page_count=doc_att.page_count,
            char_count=doc_att.char_count,
        )
        db.add(db_doc)
    if stored_docs:
        await db.commit()

    # ── Files: create one, or compute over an attached spreadsheet ───────────
    # Images still go to the vision model; a file request that arrives with
    # documents or spreadsheets (or none) is handled here.
    if not image_bytes_list:
        file_response = await _maybe_stream_file_response(
            db=db, conv_repo=conv_repo, conv_id=conv.id, user=current_user,
            message=message,
            request_id=getattr(request.state, "request_id", "") or str(uuid.uuid4()),
        )
        if file_response is not None:
            return file_response

    # Determine routing: vision, documents, or text
    has_new_images = len(image_bytes_list) > 0
    use_vision = vision_service.should_use_vision(has_new_images, conv.id)
    has_docs = bool(stored_docs) or await _ensure_document_context(db, conv.id)

    # Skills apply to the text part of every branch below (no-op when disabled)
    session_messages = await get_session_messages(current_user.id, conv.id)
    selection = await select_skills(
        db, user_id=current_user.id, org_id=current_user.org_id,
        message=message, agent_mode=agent_mode, history=session_messages,
    )

    if not use_vision:
        # Documents present (new or from earlier turns) → document Q&A pipeline
        if has_docs:
            return await _stream_document_response(
                request=request,
                db=db,
                conv_repo=conv_repo,
                conv_id=conv.id,
                user_id=current_user.id,
                org_id=current_user.org_id,
                message=message,
                repo_id=repo_id or conv.repo_id,
                agent_mode=agent_mode,
                request_id=request_id,
                session_messages=session_messages,
                selection=selection,
            )

        # No images at all — delegate to standard text pipeline
        # Build a ChatRequest and reuse the standard stream logic
        state = initial_state(
            user_message=selection.message,
            conversation_id=conv.id,
            user_id=current_user.id,
            org_id=current_user.org_id,
            request_id=request_id,
            repo_id=repo_id or conv.repo_id,
            agent_mode=agent_mode,
            active_skills=selection.skills,
        )
        state["session_messages"] = session_messages
        orch = request.app.state.orchestrator

        conv_id = conv.id
        user_id = current_user.id

        async def text_event_generator() -> AsyncGenerator[str, None]:
            full_response = ""
            start = time.monotonic()
            try:
                if capabilities_frame := capabilities_sse(selection):
                    yield capabilities_frame
                async for chunk in orch.stream(state):
                    if not chunk:
                        continue
                    full_response += chunk
                    yield f"data: {json.dumps({'type': 'token', 'content': chunk})}\n\n"

                tokens_used = len(full_response) // 4
                latency_ms = int((time.monotonic() - start) * 1000)
                assistant_msg = await conv_repo.add_message(
                    conversation_id=conv_id, role="assistant",
                    content=full_response, agent_used="coding_agent",
                    tokens_used=tokens_used, latency_ms=latency_ms,
                )
                await db.commit()
                await record_skill_usage(db, selection.refs, message_id=assistant_msg.id)
                await push_session_message(user_id, conv_id, "user", message)
                await push_session_message(user_id, conv_id, "assistant", full_response)
                yield f"data: {json.dumps({'type': 'done', 'conversation_id': conv_id, 'message_id': assistant_msg.id, 'tokens_used': tokens_used, 'latency_ms': latency_ms, **done_extras(selection)})}\n\n"
            except Exception as e:
                from loguru import logger
                logger.exception(f"Vision text fallback stream error: {e}")
                yield f"data: {json.dumps({'type': 'error', 'message': str(e), 'conversation_id': conv_id})}\n\n"

        return StreamingResponse(
            text_event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    # ── Vision pipeline ───────────────────────────────────────────────────────
    # Run intelligence engine for system prompt (reuse existing pipeline)
    system_prompt = ""
    try:
        state = initial_state(
            user_message=selection.message,
            conversation_id=conv.id,
            user_id=current_user.id,
            org_id=current_user.org_id,
            request_id=request_id,
            repo_id=repo_id or conv.repo_id,
            agent_mode=agent_mode,
            active_skills=selection.skills,
        )
        state["session_messages"] = session_messages
        from app.intelligence.engine import get_engine
        engine_result = await get_engine().prepare(state)
        if not engine_result.is_blocked:
            system_prompt = engine_result.system_prompt
    except Exception as e:
        from loguru import logger
        logger.warning(f"Intelligence engine failed for vision (non-blocking): {e}")

    # Mixed upload (images + documents): give the vision model the extracted
    # document text too, so questions can span both.
    if has_docs:
        try:
            doc_block = await doc_service.build_document_block(conv.id, max_chars=8000)
            if doc_block:
                system_prompt = (
                    (system_prompt + "\n\n") if system_prompt else ""
                ) + doc_block
        except Exception as e:
            from loguru import logger
            logger.warning(f"Document block build failed for vision (non-blocking): {e}")

    conv_id = conv.id
    user_id = current_user.id

    async def vision_event_generator() -> AsyncGenerator[str, None]:
        full_response = ""
        start = time.monotonic()
        try:
            if capabilities_frame := capabilities_sse(selection):
                yield capabilities_frame
            async for chunk in vision_service.chat_stream(
                message=selection.message,
                conversation_id=conv_id,
                image_bytes=image_bytes_list if has_new_images else None,
                system_prompt=system_prompt,
                session_messages=session_messages,
            ):
                if not chunk:
                    continue
                full_response += chunk
                yield f"data: {json.dumps({'type': 'token', 'content': chunk})}\n\n"

            tokens_used = len(full_response) // 4
            latency_ms = int((time.monotonic() - start) * 1000)

            assistant_msg = await conv_repo.add_message(
                conversation_id=conv_id, role="assistant",
                content=full_response, agent_used="vision_agent",
                tokens_used=tokens_used, latency_ms=latency_ms,
            )
            await db.commit()
            await record_skill_usage(db, selection.refs, message_id=assistant_msg.id)

            await push_session_message(user_id, conv_id, "user", message)
            await push_session_message(user_id, conv_id, "assistant", full_response)

            yield f"data: {json.dumps({'type': 'done', 'conversation_id': conv_id, 'message_id': assistant_msg.id, 'tokens_used': tokens_used, 'latency_ms': latency_ms, **done_extras(selection)})}\n\n"

        except Exception as e:
            from loguru import logger
            logger.exception(f"Vision stream error: {e}")
            try:
                await db.rollback()
            except Exception:
                pass
            yield f"data: {json.dumps({'type': 'error', 'message': str(e), 'conversation_id': conv_id})}\n\n"

    return StreamingResponse(
        vision_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "X-Request-ID": request_id,
            "Connection": "keep-alive",
        },
    )


class UpdateConversationRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)


@router.patch("/conversations/{conversation_id}")
async def update_conversation(
    conversation_id: str,
    req: UpdateConversationRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Update conversation title."""
    conv_repo = ConversationRepository(db)
    conv = await conv_repo.get_by_id(conversation_id)
    
    if not conv:
        raise HTTPException(404, "Conversation not found")
    if conv.user_id != current_user.id:
        raise HTTPException(403, "Access denied")
    
    await conv_repo.update_title(conversation_id, req.title)
    await db.commit()
    
    return {"id": conversation_id, "title": req.title}


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a conversation and all its messages."""
    conv_repo = ConversationRepository(db)
    conv = await conv_repo.get_by_id(conversation_id)
    
    if not conv:
        raise HTTPException(404, "Conversation not found")
    if conv.user_id != current_user.id:
        raise HTTPException(403, "Access denied")
    
    await conv_repo.delete_conversation(conversation_id)
    await db.commit()
    
    return {"id": conversation_id, "deleted": True}


@router.post("/conversations/{conversation_id}/pin")
async def pin_conversation(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Pin a conversation to the top."""
    conv_repo = ConversationRepository(db)
    conv = await conv_repo.get_by_id(conversation_id)
    
    if not conv:
        raise HTTPException(404, "Conversation not found")
    if conv.user_id != current_user.id:
        raise HTTPException(403, "Access denied")
    
    await conv_repo.pin_conversation(conversation_id, current_user.id)
    await db.commit()
    
    return {"id": conversation_id, "is_pinned": True}


@router.delete("/conversations/{conversation_id}/messages/from/{message_id}")
async def truncate_messages_from(
    conversation_id: str,
    message_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a message and all messages after it in the conversation."""
    from sqlalchemy import delete as sql_delete
    conv_repo = ConversationRepository(db)
    conv = await conv_repo.get_by_id(conversation_id)

    if not conv:
        raise HTTPException(404, "Conversation not found")
    if conv.user_id != current_user.id:
        raise HTTPException(403, "Access denied")

    target = next((m for m in conv.messages if m.id == message_id), None)
    if not target:
        raise HTTPException(404, "Message not found")

    # Collect IDs to delete agent_executions, images, and documents first (FK constraint)
    msg_ids = [m.id for m in conv.messages if m.created_at >= target.created_at]
    await db.execute(
        sql_delete(AgentExecution).where(AgentExecution.message_id.in_(msg_ids))
    )
    await db.execute(
        sql_delete(MessageImageModel).where(MessageImageModel.message_id.in_(msg_ids))
    )
    await db.execute(
        sql_delete(MessageDocumentModel).where(MessageDocumentModel.message_id.in_(msg_ids))
    )
    await db.execute(
        sql_delete(Message).where(
            Message.conversation_id == conversation_id,
            Message.created_at >= target.created_at,
        )
    )
    await db.commit()
    return {"deleted_from": message_id}


@router.delete("/conversations/{conversation_id}/messages/{message_id}")
async def delete_single_message(
    conversation_id: str,
    message_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a single message by ID (and its agent_executions)."""
    from sqlalchemy import delete as sql_delete
    conv_repo = ConversationRepository(db)
    conv = await conv_repo.get_by_id(conversation_id)

    if not conv:
        raise HTTPException(404, "Conversation not found")
    if conv.user_id != current_user.id:
        raise HTTPException(403, "Access denied")

    target = next((m for m in conv.messages if m.id == message_id), None)
    if not target:
        raise HTTPException(404, "Message not found")

    # Delete agent_executions, images, and documents first to satisfy FK constraint
    await db.execute(
        sql_delete(AgentExecution).where(AgentExecution.message_id == message_id)
    )
    await db.execute(
        sql_delete(MessageImageModel).where(MessageImageModel.message_id == message_id)
    )
    await db.execute(
        sql_delete(MessageDocumentModel).where(MessageDocumentModel.message_id == message_id)
    )
    await db.execute(sql_delete(Message).where(Message.id == message_id))
    await db.commit()
    return {"deleted": message_id}


@router.delete("/conversations/{conversation_id}/pin")
async def unpin_conversation(
    conversation_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Unpin a conversation."""
    conv_repo = ConversationRepository(db)
    conv = await conv_repo.get_by_id(conversation_id)
    
    if not conv:
        raise HTTPException(404, "Conversation not found")
    if conv.user_id != current_user.id:
        raise HTTPException(403, "Access denied")
    
    await conv_repo.unpin_conversation(conversation_id)
    await db.commit()
    
    return {"id": conversation_id, "is_pinned": False}
