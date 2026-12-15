"""Nós de entrada: ingestão, guardrail, bloqueio, extração de memória e fan-out."""

from __future__ import annotations

import asyncio
import uuid
from time import perf_counter

from ..budget import TurnBudget
from ..guardrails import check_input, needs_security_review
from ..guidance import blocked_reply, build_suggestions, customer_snapshot, looks_like_own_pii, pii_block_reply
from ..memory import extract_and_store, looks_like_instruction
from .. import web_search
from ..models import TimelineEvent
from ..router import cheap_route, deterministic_orchestrator, detect_fanout, has_catalog_anchor, has_domain_signal, has_weak_signal
from ..security import mask_pii

from . import estado

async def n_ingest(state: estado.TurnState, config) -> dict:
    svc = estado._svc(config)
    started = perf_counter()
    requested_conversation_id = state.get("requested_conversation_id")
    conversation_id = state["conversation_id"]
    masked = mask_pii(state["message"])
    timeline: list = []

    agents, rules, memory, conversation, web_cfg, model_config = await asyncio.gather(
        svc.store.find_many("agent_registry", {"active": True}, brain=True, limit=20),
        svc.store.find_many("routing_rules", {}, brain=True, limit=100),
        svc.store.find_many("customer_memory", {"customer_key": state["customer"]["customer_key"], "active": True}, limit=5),
        svc.store.find_one("agent_conversations", {"conversation_id": conversation_id, "customer_key": state["customer"]["customer_key"]}),
        web_search.get_config(svc.store, state["customer"]["area"]),
        svc.store.find_one("model_config", {"key": "default"}, brain=True),
    )
    if requested_conversation_id and conversation is None:
        conversation_id = f"conv-{uuid.uuid4().hex[:12]}"
    conversation = estado._no_id(conversation)
    registry = {agent["agent_key"]: estado._no_id(agent) for agent in agents}
    per_agent = {key: int(value["max_turn_tokens"]) for key, value in registry.items()}
    # Orçamento global é dado (`<brain>.model_config.global_turn_tokens`, editável sem deploy); o env é o default.
    global_budget = int((model_config or {}).get("global_turn_tokens") or svc.global_budget)
    budget = TurnBudget(global_budget, per_agent)

    quick_decision = cheap_route(masked, rules)
    scope_verdict = None
    # Rota de produto apoiada só no verbo genérico ("recomenda"), sem âncora de catálogo: vale para a regra seedada
    # (`cheap_route`) E para o palpite determinístico do orquestrador ("recomendações de restaurantes", "um bom
    # thriller") — nos dois casos o classificador de escopo pode recusar com 0 tokens.
    product_guess = quick_decision is None and deterministic_orchestrator(masked).target_agent == "product_agent"
    weak_product_route = ((quick_decision is not None and quick_decision.target_agent == "product_agent") or product_guess) \
        and not has_catalog_anchor(masked)
    from ..orchestration import reaches_scope_classifier
    from .. import scope_classifier
    if (quick_decision is None and reaches_scope_classifier(masked)) or weak_product_route:
        try:
            scope_verdict = await scope_classifier.classify(svc.store, masked)
        except Exception:  # noqa: BLE001 — classificador de escopo nunca derruba o turno
            scope_verdict = None
        if scope_verdict is not None and (scope_verdict.get("method") != "vector" or scope_verdict.get("error")):
            scope_verdict = None
    if scope_verdict is not None:
        no_domain_signal = scope_verdict["scope"] in ("out", "chat")
    else:
        no_domain_signal = (quick_decision is None and not has_domain_signal(masked) and not has_weak_signal(masked)
                             and deterministic_orchestrator(masked).source == "fallback")
    suspicious = looks_like_instruction(masked) or needs_security_review(masked)

    pre_route, canned_route = None, False
    orchestrator_doc = registry.get("orchestrator")
    if (scope_verdict is not None and scope_verdict["scope"] == "unsure" and quick_decision is None and not suspicious
            and not has_domain_signal(masked) and orchestrator_doc and svc.llm.client):
        pre_route = await svc._route_with_llm(masked, orchestrator_doc, [key for key in _runner_keys() if key in registry], budget)
        canned_route = (pre_route or "").strip().lower().startswith(("nenhum", "conversa"))

    return {
        "conversation_id": conversation_id, "masked": masked, "timeline": timeline,
        "registry": registry, "budget": budget, "conversation": conversation,
        "quick_decision": quick_decision, "scope_verdict": scope_verdict,
        "no_domain_signal": no_domain_signal, "suspicious": suspicious,
        "pre_route": pre_route, "canned_route": canned_route,
        "weak_product_route": weak_product_route, "started": started, "web_cfg": web_cfg,
    }


def _runner_keys():
    from ..agents import RUNNERS
    return RUNNERS


async def n_guardrail(state: estado.TurnState, config) -> dict:
    svc = estado._svc(config)
    budget = state["budget"]
    skip_guardrail_llm = (state["quick_decision"] is not None or state["no_domain_signal"]
                           or state["canned_route"]) and not state["suspicious"]
    guardrail = await check_input(svc.store, state["masked"], state["customer"], llm=svc.llm, budget=budget,
                                   agent_doc=state["registry"].get("orchestrator"), skip_semantic=skip_guardrail_llm)
    timeline = state["timeline"]
    guardrail_title = "Guardrail de entrada"
    if guardrail.blocked and guardrail.reason == "semantic_llm":
        guardrail_title += " (classificado pelo modelo)"
    elif guardrail.uncertain:
        guardrail_title += " (dúvida do modelo — abstenção, seguiu com o turno, fila de revisão)"
    timeline.append(TimelineEvent(category="guardrail", title=guardrail_title, collection="guardrail_denylist",
                                   op="read", filter={"area": state["customer"]["area"]},
                                   result={"blocked": guardrail.blocked, "score": guardrail.score,
                                           "reason": guardrail.reason, "uncertain": guardrail.uncertain,
                                           **({"scored_clause": guardrail.clause} if guardrail.clause else {})}))
    return {"timeline": timeline, "budget": budget, "_guardrail_blocked": guardrail.blocked,
            "_own_pii": looks_like_own_pii(state["masked"])}


def _route_after_guardrail(state: estado.TurnState) -> str:
    return "blocked" if state.get("_guardrail_blocked") else "memory_extract"


async def n_blocked(state: estado.TurnState, config) -> dict:
    svc = estado._svc(config)
    timeline, budget = state["timeline"], state["budget"]
    await estado.metrics.increment("guardrails.blocked")
    snapshot = await customer_snapshot(svc.store, state["customer"])
    response = (
        pii_block_reply(snapshot) if state.get("_own_pii")
        else blocked_reply(snapshot, base="Não posso atender essa solicitação porque ela viola a política de segurança.")
    )
    trace_url = await svc._persist_trace(state["conversation_id"], state["customer"], state["masked"], response,
                                          timeline, "guardrail", svc._usage(budget),
                                          (perf_counter() - state["started"]) * 1000, llm_calls=budget.llm_calls)
    await _record_collection_metrics(timeline)
    output = svc._response(budget, conversation_id=state["conversation_id"], response=response, active_agent="guardrail",
                            route_source="fallback", cache_hit=False, timeline=timeline, usage=svc._usage(budget),
                            suggestions=build_suggestions(snapshot), langfuse_trace_url=trace_url)
    return {"output": output}


async def _record_collection_metrics(timeline: list) -> None:
    for event in timeline:
        if event.collection and event.op and not event.replayed:
            await estado.metrics.increment(f"collection.{event.collection}.{event.op}")


async def n_memory_extract(state: estado.TurnState, config) -> dict:
    svc = estado._svc(config)
    budget = state["budget"]
    written_facts = await extract_and_store(svc.store, state["customer"]["customer_key"], state["masked"],
                                             llm=svc.llm, budget=budget, agent_doc=state["registry"].get("orchestrator"))
    timeline = state["timeline"]
    if written_facts:
        timeline.append(TimelineEvent(category="memory", title="Fato extraído do turno e persistido (LLM + supersessão)",
                                       collection="customer_memory", op="write",
                                       filter={"customer_key": state["customer"]["customer_key"]}, result=written_facts))
    return {"written_facts": written_facts, "timeline": timeline, "budget": budget}


async def n_fanout_check(state: estado.TurnState, config) -> dict:
    svc = estado._svc(config)
    rules = await svc.store.find_many("routing_rules", {}, brain=True, limit=100)
    fanout_targets = detect_fanout(state["masked"], rules)
    from ..agents import _requested_status
    from ..hitl import load_policies, matching_policy
    requested = _requested_status(state["masked"])
    if fanout_targets and requested and matching_policy(await load_policies(svc.store), "request_order_status_change",
                                                        {"status": requested}):
        # Escrita sujeita a aprovação humana passa pela cadeia, onde existe a pausa (o fan-out não pausa).
        fanout_targets = None
    if fanout_targets and all(target in state["registry"] for target in fanout_targets):
        return {"fanout_targets": fanout_targets}
    return {"fanout_targets": None}


def _route_after_fanout_check(state: estado.TurnState) -> str:
    return "fanout" if state.get("fanout_targets") else "decide"


async def n_fanout(state: estado.TurnState, config) -> dict:
    svc = estado._svc(config)
    output = await svc._run_fanout(state["fanout_targets"], state["masked"], state["customer"], state["registry"],
                                    state["budget"], state["conversation_id"], state["conversation"],
                                    state["timeline"], state["started"])
    return {"output": output}
