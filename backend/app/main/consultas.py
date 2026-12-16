"""Agentes, cenários, conversa recente, handoffs, decisões, revisões, memória, inspetor e guardrails."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Query, status
from ..cascade import CACHE_POLICY
from ..database import DataStore, get_store
from ..decisions import decision_trail
from ..reviews import list_reviews
from ..security import current_customer, require_admin

from . import nucleo

@nucleo.app.get("/api/agents")
async def agents(_: Annotated[dict, Depends(current_customer)], store: DataStore = Depends(get_store)):
    items = await store.find_many("agent_registry", {}, brain=True, limit=20)
    return [{key: value for key, value in item.items() if key != "_id"} for item in items]


@nucleo.app.get("/api/demo-scenarios")
async def demo_scenarios(customer: Annotated[dict, Depends(current_customer)], store: DataStore = Depends(get_store)):
    """Roteiro versionado no plano de coordenação; UI, warmup e eval usam a mesma fonte."""
    items = await store.find_many(
        "demo_scenarios",
        {"customer_key": customer["customer_key"]},
        brain=True,
        limit=20,
        sort=[("position", 1)],
    )
    public_keys = ("scenario_id", "position", "label", "message", "capabilities")
    return [{key: item[key] for key in public_keys if key in item} for item in items]


@nucleo.app.get("/api/conversations/latest")
async def latest_conversation(customer: dict = Depends(current_customer), store: DataStore = Depends(get_store)):
    conversations = await store.find_many("agent_conversations", {"customer_key": customer["customer_key"]}, limit=1, sort=[("updated_at", -1)])
    if not conversations:
        return None
    conversation = {key: value for key, value in conversations[0].items() if key != "_id"}
    # sem isso, retomar a conversa mostra o texto certo mas a timeline/esteira ficam vazias — parece que o
    # multi-agent não rodou, quando na verdade só não foi recarregado o raio-x do último turno.
    traces = await store.find_many("agent_traces", {"conversation_id": conversation["conversation_id"]}, limit=1, sort=[("at", -1)])
    if traces:
        trace = traces[0]
        conversation["last_timeline"] = trace.get("timeline", [])
        conversation["last_usage"] = trace.get("usage", {})
        conversation["last_llm_calls"] = trace.get("llm_calls", [])
        conversation["last_economics"] = trace.get("economics", {})
    # Pausa HITL ainda pendente nesta conversa: a tela reaberta mostra o cartão "Aguardando analista".
    pending = await store.find_many("pending_reviews", {
        "customer_key": customer["customer_key"], "conversation_id": conversation["conversation_id"],
        "status": "pending"}, limit=10, sort=[("created_at", -1)])
    # `evidence.kind` filtrado aqui: o store em memória do DEMO_MODE não casa caminho com ponto.
    paused = [r for r in pending if (r.get("evidence") or {}).get("kind") == "hitl_interrupt"]
    if paused:
        evidence = paused[0].get("evidence") or {}
        conversation["awaiting_approval"] = {"review_id": paused[0]["review_id"], "tool": evidence.get("tool"),
                                             "args": evidence.get("args") or {}, "agent": paused[0].get("agent"),
                                             "reason": paused[0].get("reasoning")}
    return conversation


@nucleo.app.get("/api/handoffs")
async def handoffs(conversation_id: str = Query(min_length=4, max_length=80), customer: dict = Depends(current_customer), store: DataStore = Depends(get_store)):
    owner = await store.find_one("agent_conversations", {"conversation_id": conversation_id, "customer_key": customer["customer_key"]})
    if not owner:
        return []
    items = await store.find_many("agent_handoffs", {"conversation_id": conversation_id}, limit=100, sort=[("at", 1)])
    return [{key: value for key, value in item.items() if key != "_id"} for item in items]


@nucleo.app.get("/api/decisions")
async def decisions(
    subject_id: str | None = Query(default=None, max_length=64),
    customer: dict = Depends(current_customer),
    store: DataStore = Depends(get_store),
):
    """Trilha de conformidade do próprio chamador: decisões imutáveis + eventos de auditoria.

    A `customer_key` vem do JWT, nunca do query string — a trilha de um cliente não é
    alcançável por outro nem informando o subject_id certo.
    """
    return await decision_trail(store, customer["customer_key"], subject_id=subject_id)


@nucleo.app.get("/api/reviews")
async def my_reviews(
    status_filter: str = Query(default="pending", pattern="^(pending|resolved)$", alias="status"),
    customer: dict = Depends(current_customer),
    store: DataStore = Depends(get_store),
):
    """Casos do próprio cliente que estão (ou estiveram) aguardando decisão humana."""
    # O cliente vê o caso e a decisão; quem decidiu, a nota interna e a evidência ficam com o analista.
    private = ("resolved_by", "note", "evidence")
    return [{k: v for k, v in review.items() if k not in private}
            for review in await list_reviews(store, customer_key=customer["customer_key"], status=status_filter)]


@nucleo.app.get("/api/memory/{customer_key}")
async def memory(customer_key: str, customer: dict = Depends(current_customer), store: DataStore = Depends(get_store)):
    if customer_key != customer["customer_key"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "memória pertence a outra identidade")
    items = await store.find_many("customer_memory", {"customer_key": customer_key, "active": True}, limit=50)
    return [{key: value for key, value in item.items() if key != "_id"} for item in items]


# Painel "ai_brain" da demo: mostra ao cliente, coleção por coleção, o que a cascata
# checou ANTES de gastar token com o LLM. Sempre filtrado pelo customer_key do JWT —
# nunca aceita customer_key vindo do path para outra identidade, mesmo doc próprio.
INSPECTOR_COLLECTIONS = {
    "cache": "semantic_cache",
    "short": "short_term_memory",
    "long": "long_term_memory",
    "facts": "customer_memory",
}


@nucleo.app.get("/api/inspector/{view}")
async def inspector(
    view: str,
    conversation_id: str | None = None,
    customer: dict = Depends(current_customer),
    store: DataStore = Depends(get_store),
):
    collection = INSPECTOR_COLLECTIONS.get(view)
    if not collection:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "visão de inspetor desconhecida")
    query = {"customer_key": customer["customer_key"]}
    if view == "cache":
        query["cache_policy"] = CACHE_POLICY
    if view == "facts":
        query["active"] = True
    if view == "short":
        # Memória de CURTO prazo é por sessão. Filtrar só por customer_key mostrava as
        # conversas anteriores todas: abrir uma aba nova, sem ter perguntado nada, exibia
        # 5 documentos — e o painel passava a contradizer o próprio conceito que ele existe
        # para provar. Sem conversa ativa, o correto é vir vazio.
        query["session_id"] = conversation_id or "__sem_conversa__"
    items = await store.find_many(collection, query, limit=30, sort=[("created_at", -1)])
    return {
        "view": view,
        "collection": collection,
        "customer_key": customer["customer_key"],
        "items": [{key: value for key, value in item.items() if key != "_id"} for item in items],
    }


# Admin-only: eventos/candidatos/denylist expõem mensagens de OUTROS clientes
# (tentativas de manipulação, PII mascarada) — não é dado de cliente comum.
@nucleo.app.get("/api/guardrails/{view}", dependencies=[Depends(require_admin)])
async def guardrails(view: str, store: DataStore = Depends(get_store)):
    mapping = {"events": "guardrail_events", "candidates": "guardrail_candidates", "denylist": "guardrail_denylist"}
    collection = mapping.get(view)
    if not collection:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "visão de guardrail desconhecida")
    items = await store.find_many(collection, {}, limit=100, sort=[("at" if view == "events" else "created_at", -1)])
    # `candidate_id` (o _id em texto) é o que POST .../candidates/{id}/approve espera.
    return [{**{key: value for key, value in item.items() if key != "_id"},
             **({"candidate_id": str(item["_id"])} if view == "candidates" and "_id" in item else {})} for item in items]
