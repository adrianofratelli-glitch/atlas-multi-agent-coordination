"""Crash/resume da demo e cards A2A dos agentes."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from ..database import DataStore, get_store
from ..models import ChatRequest
from ..security import current_customer, request_identity_key

from . import nucleo

@nucleo.app.post("/api/demo/crash-resume")
async def demo_crash_resume(request: Request, payload: ChatRequest,
                            customer: Annotated[dict, Depends(current_customer)], store: DataStore = Depends(get_store)):
    """Derruba o turno de propósito antes do 2º hop e retoma do checkpoint no Atlas.

    Prova o que o checkpointer garante: o hop concluído (e sua escrita) não roda de novo."""
    if not nucleo.settings.demo_token_issuance_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "demo desabilitada")
    if not nucleo.limiter.allow(request_identity_key(request, f"crash:{customer['customer_key']}")):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "limite de requisições excedido")
    from .. import orchestration_graph
    service = request.app.state.orchestrator
    conversation_id = payload.conversation_id or f"conv-{uuid.uuid4().hex[:12]}"
    turn_key = uuid.uuid4().hex[:12]
    thread_id = orchestration_graph.checkpoint_thread_id(customer, conversation_id, turn_key)
    try:
        output = await orchestration_graph.run_turn(service, payload.message, customer, conversation_id,
                                                    crash_before_hop=1, turn_key=turn_key)
        return {"crashed": False, "note": "o turno terminou antes do 2º hop (cadeia de um agente)",
                "result": output.model_dump(mode="json")}
    except orchestration_graph.SimulatedCrash as exc:
        crashed_at = str(exc)
    except Exception as exc:  # noqa: BLE001 — demo nunca vira 500
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"turno falhou: {type(exc).__name__}") from exc
    try:
        graph = orchestration_graph.get_graph(store.settings)
        snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
        before = {"next_nodes": list(snapshot.next), "checkpoint_id": snapshot.config["configurable"].get("checkpoint_id"),
                  "hops_done": len((snapshot.values or {}).get("board") or [])}
        output = await orchestration_graph.resume_after_crash(service, thread_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"retomada falhou: {type(exc).__name__}") from exc
    real_conversation = output.conversation_id if output else conversation_id
    handoffs = await store.find_many("agent_handoffs", {"conversation_id": real_conversation}, limit=20)
    pairs = [(h["from_agent"], h["to_agent"]) for h in handoffs]
    return {"crashed": True, "crash": crashed_at, "checkpoint_before_resume": before,
            "handoffs_written": len(handoffs), "duplicated_handoffs": len(pairs) - len(set(pairs)),
            "result": output.model_dump(mode="json") if output else None}


# ---------------------------------------------------------------- A2A (Agent2Agent 1.0): agentes como cards

@nucleo.app.get("/.well-known/agent-card.json")
async def a2a_agent_card(request: Request, store: DataStore = Depends(get_store)):
    """Card público do serviço coordenado, gerado do `agent_registry` (registry é dado → card é query)."""
    from ..agent_cards import system_card
    agents_docs = await store.find_many("agent_registry", {}, brain=True, limit=50)
    return JSONResponse(system_card(agents_docs, nucleo.settings.public_base_url or str(request.base_url).rstrip("/")))


@nucleo.app.get("/api/agents/{agent_key}/card")
async def a2a_single_agent_card(agent_key: str, request: Request, store: DataStore = Depends(get_store)):
    from ..agent_cards import agent_card
    doc = await store.find_one("agent_registry", {"agent_key": agent_key}, brain=True)
    if not doc or not doc.get("active", True):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agente desconhecido ou inativo")
    return JSONResponse(agent_card(doc, nucleo.settings.public_base_url or str(request.base_url).rstrip("/")))
