"""Admin de agentes, revisões HITL, candidatos de guardrail, eval, coordenação agêntica e A/B de arquiteturas."""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request, status
from ..budget import BudgetExceeded
from ..database import DataStore, get_store, utcnow
from ..reviews import list_reviews, override_rate, resolve_review
from ..models import AgentUpdate, CompareRequest, HitlPolicyUpdate, ReviewResolution
from ..security import current_customer, request_identity_key, require_admin

from . import nucleo

@nucleo.app.patch("/api/admin/agents/{agent_key}", dependencies=[Depends(require_admin)])
async def update_agent(agent_key: str, payload: AgentUpdate, store: DataStore = Depends(get_store)):
    update = {key: value for key, value in payload.model_dump().items() if value is not None}
    if not update:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "nenhuma alteração")
    if "allowed_tools" in update:
        from ..tools import TOOLS
        own = {name for name, spec in TOOLS.items() if spec.agent == agent_key}
        unknown = sorted(set(update["allowed_tools"]) - own)
        if unknown and agent_key != "orchestrator":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"tools que não pertencem a {agent_key}: {unknown}")
    changed = await store.update_one("agent_registry", {"agent_key": agent_key}, {"$set": update}, brain=True)
    if not changed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agente não encontrado")
    await store.insert_one("admin_audit", {"action": "agent.update", "target": agent_key, "changes": update, "at": utcnow()})
    return {"ok": True, "agent_key": agent_key, "changes": update}


@nucleo.app.get("/api/admin/reviews", dependencies=[Depends(require_admin)])
async def pending_reviews(
    status_filter: str = Query(default="pending", pattern="^(pending|resolved)$", alias="status"),
    store: DataStore = Depends(get_store),
):
    """Fila do analista: todos os casos pausados, de todos os clientes."""
    return {"reviews": await list_reviews(store, status=status_filter),
            "override": await override_rate(store)}


@nucleo.app.post("/api/admin/reviews/{review_id}/resolve", dependencies=[Depends(require_admin)])
async def resolve_pending_review(request: Request, review_id: str, payload: ReviewResolution, store: DataStore = Depends(get_store)):
    """Fecha a pausa: grava a decisão humana (imutável) e devolve o caso ao agente.

    O handoff de volta é gravado em `agent_handoffs`, então a UI do cliente é notificada ao vivo
    pelo Change Stream que já existe — sem canal novo.
    """
    try:
        resolved = await resolve_review(store, review_id, human_decision=payload.decision,
                                        resolved_by=payload.resolved_by, note=payload.note)
    except RuntimeError as exc:
        # A decisão final não foi registrada, então a revisão continua pendente de propósito.
        # 503 e não 500: é uma falha transitória de gravação, e repetir a chamada é a ação certa.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    if not resolved:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "revisão não encontrada ou já resolvida")
    await store.insert_one("admin_audit", {"action": "review.resolve", "target": review_id,
                                           "changes": {"decision": payload.decision}, "at": utcnow()})
    evidence = resolved.get("evidence") or {}
    if evidence.get("kind") == "hitl_interrupt":
        # Pausa de verdade (LangGraph interrupt): retoma o MESMO thread do checkpoint com a decisão.
        from .. import orchestration_graph
        decision = {"approved": payload.decision in ("approve", "approve_replacement", "refund"),
                    "resolved_by": payload.resolved_by, "note": payload.note}
        try:
            # Thread GRAVADA na revisão (uma por turno) + conferência do review_id da pausa pendente.
            output = await orchestration_graph.resume_turn(request.app.state.orchestrator, evidence["thread_id"],
                                                           decision, review_id=review_id)
        except Exception as exc:  # noqa: BLE001 — a decisão humana já está gravada; a retomada pode ser repetida
            nucleo.log("hitl_resume_failed", review_id=review_id, error=type(exc).__name__)
            output = None
        resolved["resumed_turn"] = output.model_dump(mode="json") if output else None
        if output is None:
            # A cadeia ainda não chegou ao ponto de aprovação: a decisão gravada é lida lá (n_approval).
            resolved["resume_note"] = ("decisão gravada; o turno aplica ao chegar no ponto de aprovação "
                                       "(se não aparecer, use Continuar turno)")
        if output:
            # Avisa a tela do cliente DEPOIS de a resposta retomada estar gravada (o handoff do revisor,
            # gravado na transação da decisão, chega antes dela).
            await store.insert_one("agent_handoffs", {
                "conversation_id": output.conversation_id, "customer_key": resolved["customer_key"],
                "from_agent": resolved.get("agent") or "order_agent", "to_agent": "orchestrator",
                "reason": "turno retomado após decisão humana", "at": utcnow()})
    return resolved


@nucleo.app.post("/api/admin/reviews/{review_id}/continue", dependencies=[Depends(require_admin)])
async def continue_review_turn(request: Request, review_id: str, store: DataStore = Depends(get_store)):
    """Repete a retomada de um turno cuja escrita aprovada falhou (o nó `apply_approved` é idempotente)."""
    from .. import orchestration_graph
    review = await store.find_one("pending_reviews", {"review_id": review_id})
    thread_id = ((review or {}).get("evidence") or {}).get("thread_id")
    if not review or review.get("status") != "resolved" or not thread_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "revisão resolvida com turno pausado não encontrada")
    try:
        output = await orchestration_graph.continue_thread(request.app.state.orchestrator, thread_id)
        if output is None:
            # Pausa ainda pendente (a retomada da decisão falhou antes de aplicar): reenvia a decisão GRAVADA.
            output = await orchestration_graph.resume_turn(request.app.state.orchestrator, thread_id,
                                                           orchestration_graph.decision_from_review(review),
                                                           review_id=review_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"retomada falhou: {type(exc).__name__}") from exc
    if output is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "nada a retomar nesta thread")
    return output.model_dump(mode="json")


@nucleo.app.post("/api/admin/guardrails/candidates/{candidate_id}/approve", dependencies=[Depends(require_admin)])
async def approve_candidate(candidate_id: str, store: DataStore = Depends(get_store)):
    candidate_key: object = candidate_id
    try:
        from bson import ObjectId
        candidate_key = ObjectId(candidate_id) if ObjectId.is_valid(candidate_id) else candidate_id
    except ImportError:  # pragma: no cover
        pass
    candidate = await store.find_one("guardrail_candidates", {"_id": candidate_key})
    if not candidate:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "candidato não encontrado")
    phrase = candidate["text"]
    await store.replace_one("guardrail_denylist", {"phrase_norm": phrase.lower()}, {"phrase": phrase, "phrase_norm": phrase.lower(), "active": True}, upsert=True)
    await store.update_one("guardrail_candidates", {"_id": candidate_key}, {"$set": {"status": "approved"}})
    await store.insert_one("admin_audit", {"action": "guardrail.approve", "target": candidate_id, "at": utcnow()})
    return {"ok": True}


@nucleo.app.get("/api/eval/runs", dependencies=[Depends(require_admin)])
async def eval_runs(store: DataStore = Depends(get_store)):
    """Histórico de qualidade (GoalSuccessRate por caso) — gravado por backend/eval.py a cada execução."""
    items = await store.find_many("eval_runs", {}, limit=30, sort=[("at", -1)])
    return [{key: value for key, value in item.items() if key != "_id"} for item in items]


# ---------------------------------------------------------------- coordenação agêntica (ADR-011/012/013)


@nucleo.app.get("/api/tools")
async def tool_catalog(_: Annotated[dict, Depends(current_customer)], store: DataStore = Depends(get_store)):
    """Catálogo de tools reais e quais o `agent_registry` libera para cada agente agora."""
    from ..tools import TOOLS, tools_for
    agents_docs = await store.find_many("agent_registry", {}, brain=True, limit=20)
    enabled = {doc["agent_key"]: [spec.name for spec in tools_for(doc, doc["agent_key"])] for doc in agents_docs}
    return {"tools": [{"name": spec.name, "agent": spec.agent, "effect": spec.effect, "description": spec.description,
                       "enabled": spec.name in enabled.get(spec.agent, [])} for spec in TOOLS.values()],
            "enabled_by_agent": enabled}


@nucleo.app.get("/api/graph/topology")
async def graph_topology(_: Annotated[dict, Depends(current_customer)], store: DataStore = Depends(get_store)):
    """Nós e arestas para o grafo ao vivo: agentes do registry + nós do StateGraph do turno."""
    from ..orchestration import ALLOWED_REVISITS
    agents_docs = await store.find_many("agent_registry", {}, brain=True, limit=20)
    return {
        "agents": [{"agent_key": d["agent_key"], "label": d.get("label"), "active": d.get("active", False),
                    "model": d.get("model")} for d in agents_docs],
        "graph_nodes": ["ingest", "guardrail", "memory_extract", "fanout_check", "decide", "cache_lookup",
                        "chain_prepare", "agent_hop", "approval", "consolidate", "finalize"],
        "allowed_revisits": [list(pair) for pair in ALLOWED_REVISITS],
    }


@nucleo.app.get("/api/blackboard/latest")
async def latest_blackboard(conversation_id: str = Query(min_length=4, max_length=80),
                            customer: dict = Depends(current_customer), store: DataStore = Depends(get_store)):
    rows = await store.find_many("turn_blackboard", {"conversation_id": conversation_id,
                                                     "customer_key": customer["customer_key"]},
                                 limit=1, sort=[("created_at", -1)])
    return {key: value for key, value in rows[0].items() if key != "_id"} if rows else None


@nucleo.app.get("/api/memory-typed")
async def typed_memory(customer: dict = Depends(current_customer), store: DataStore = Depends(get_store)):
    """Memória por tipo: semântica (fatos), episódica (episódios), procedural (como o time trabalha)."""
    key = customer["customer_key"]
    facts = await store.find_many("customer_memory", {"customer_key": key, "active": True}, limit=20)
    episodes = await store.find_many("long_term_memory", {"customer_key": key}, limit=10, sort=[("created_at", -1)])
    agents_docs = await store.find_many("agent_registry", {"active": True}, brain=True, limit=20)
    rules = await store.find_many("routing_rules", {}, brain=True, limit=50)
    policies = await store.find_many("hitl_policies", {}, brain=True, limit=20)
    strip = lambda doc: {k: v for k, v in doc.items() if k not in ("_id", "embedding", "embedding_v2")}  # noqa: E731
    return {
        "semantic": {"collection": "customer_memory", "items": [strip(d) for d in facts]},
        "episodic": {"collection": "long_term_memory", "items": [strip(d) for d in episodes]},
        "procedural": {"collections": ["agent_registry", "routing_rules", "hitl_policies"],
                       "agents": [{"agent_key": d["agent_key"], "label": d.get("label"),
                                   "allowed_tools": d.get("allowed_tools")} for d in agents_docs],
                       "routing_rules": len(rules),
                       "hitl_policies": [strip(d) for d in policies]},
    }


@nucleo.app.get("/api/admin/hitl-policies", dependencies=[Depends(require_admin)])
async def hitl_policies(store: DataStore = Depends(get_store)):
    items = await store.find_many("hitl_policies", {}, brain=True, limit=50)
    return [{k: v for k, v in item.items() if k != "_id"} for item in items]


@nucleo.app.patch("/api/admin/hitl-policies/{policy_id}", dependencies=[Depends(require_admin)])
async def update_hitl_policy(policy_id: str, payload: HitlPolicyUpdate, store: DataStore = Depends(get_store)):
    changed = await store.update_one("hitl_policies", {"policy_id": policy_id}, {"$set": {"active": payload.active}}, brain=True)
    if not changed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "política não encontrada")
    await store.insert_one("admin_audit", {"action": "hitl.update", "target": policy_id,
                                           "changes": {"active": payload.active}, "at": utcnow()})
    return {"ok": True, "policy_id": policy_id, "active": payload.active}


@nucleo.app.post("/api/compare")
async def compare_architectures(request: Request, payload: CompareRequest,
                                customer: Annotated[dict, Depends(current_customer)], store: DataStore = Depends(get_store)):
    """A/B single × multi na mesma pergunta, com escritas simuladas e juiz LLM."""
    # Limite próprio: um A/B custa ~2 turnos + 2 juízes.
    if not nucleo.compare_limiter.allow(request_identity_key(request, f"compare:{customer['customer_key']}")):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "limite do A/B excedido (3 por minuto)")
    from ..budget import TurnBudget
    from ..compare import compare
    from ..guardrails import check_input
    llm = request.app.state.orchestrator.llm
    orchestrator_doc = await store.find_one("agent_registry", {"agent_key": "orchestrator"}, brain=True)
    from ..security import mask_pii
    guard = await check_input(store, mask_pii(payload.message), customer, llm=llm,
                              budget=TurnBudget(20000, {"orchestrator": 20000}),
                              agent_doc={k: v for k, v in (orchestrator_doc or {}).items() if k != "_id"} or None)
    if guard.blocked:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "mensagem bloqueada pela política de segurança")
    try:
        return await asyncio.wait_for(compare(store, llm, customer, payload.message),
                                      timeout=nucleo.settings.turn_deadline_seconds * 2)
    except (TimeoutError, BudgetExceeded) as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"A/B não concluiu: {type(exc).__name__}") from exc
    except Exception as exc:  # noqa: BLE001 — degradação, nunca 500
        nucleo.log("compare_failed", error=type(exc).__name__)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "A/B indisponível agora") from exc
