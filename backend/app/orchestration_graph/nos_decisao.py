"""Nós de decisão: roteamento, fora de escopo, próximos passos e cache."""

from __future__ import annotations

from time import perf_counter

from ..cascade import cascade_lookup, cascade_store_short_term
from ..guidance import build_suggestions, customer_snapshot, greeting_reply, is_capabilities_question, is_greeting, is_meta_question, is_thanks, meta_reply, out_of_scope_reply, thanks_reply
from ..memory import active_budget
from ..models import TimelineEvent
from ..router import RouteDecision, deterministic_orchestrator, has_domain_signal, has_weak_signal

from . import estado, nos_entrada

async def n_decide(state: estado.TurnState, config) -> dict:
    svc = estado._svc(config)
    masked = state["masked"]
    decision = state["quick_decision"]
    scope_reason, chat_verdict = None, False
    if state["weak_product_route"] and state["scope_verdict"] is not None and state["scope_verdict"]["scope"] == "out":
        decision = RouteDecision("fora_de_escopo", None, "fallback", 0.0)
        scope_reason = "classificador_de_escopo"
    if decision is None:
        decision = deterministic_orchestrator(masked)
        orchestrator = state["registry"].get("orchestrator")
        llm_ok = bool(orchestrator and svc.llm.client)
        scope_verdict = state["scope_verdict"]
        if decision.source == "fallback" and not has_domain_signal(masked):
            if scope_verdict is not None:
                refuse = scope_verdict["scope"] in ("out", "chat") or (scope_verdict["scope"] == "unsure" and not llm_ok)
                reason = "classificador_de_escopo"
                chat_verdict = scope_verdict["scope"] == "chat"
            else:
                refuse = not (has_weak_signal(masked) and llm_ok)
                reason = "sem_sinal_de_dominio" if not has_weak_signal(masked) else "sinal_fraco_sem_classificador"
            if refuse:
                decision = RouteDecision("fora_de_escopo", None, "fallback", 0.0)
                scope_reason = reason
        if decision.source == "fallback" and decision.target_agent is not None and llm_ok:
            allowed = [key for key in nos_entrada._runner_keys() if key in state["registry"]]
            llm_route = state["pre_route"] if state["pre_route"] is not None else await svc._route_with_llm(
                masked, orchestrator, allowed, state["budget"])
            first_line = (llm_route or "").strip().splitlines()[0].strip().lower() if llm_route else ""
            matched = next((key for key in allowed if key.lower() == first_line), None) or next(
                (key for key in allowed if key in (llm_route or "")), None)
            if first_line.startswith("conversa"):
                decision = RouteDecision("fora_de_escopo", None, "fallback", 0.0)
                scope_reason, chat_verdict = "classificador_conversa", True
            elif first_line.startswith("nenhum") or (llm_route or "").strip().lower()[:20].startswith("nenhum"):
                decision = RouteDecision("fora_de_escopo", None, "fallback", 0.0)
                scope_reason = "classificador_nenhum"
            elif matched:
                decision = RouteDecision("classificacao_llm", matched, "orchestrator", 0.9)
            elif not has_domain_signal(masked):
                decision = RouteDecision("fora_de_escopo", None, "fallback", 0.0)
                scope_reason = "classificador_indisponivel"
    return {"decision": decision, "scope_reason": scope_reason, "chat_verdict": chat_verdict}


def _route_after_decide(state: estado.TurnState) -> str:
    decision = state["decision"]
    if decision.target_agent is None and decision.source == "fallback":
        return "out_of_scope"
    return "cache_lookup"


async def n_out_of_scope(state: estado.TurnState, config) -> dict:
    svc = estado._svc(config)
    masked, customer, timeline = state["masked"], state["customer"], state["timeline"]
    snapshot = await customer_snapshot(svc.store, customer)
    if is_greeting(masked) or is_capabilities_question(masked):
        response, titulo = greeting_reply(snapshot, customer=customer), "Abertura de conversa — orquestrador apresenta o que existe para o cliente"
    elif is_thanks(masked):
        response, titulo = thanks_reply(snapshot, customer=customer), "Encerramento cordial — conversa segue aberta"
    elif is_meta_question(masked):
        response, titulo = meta_reply(snapshot, customer=customer), "Pergunta sobre o próprio atendimento — resposta honesta sobre a arquitetura"
    elif state["chat_verdict"]:
        response, titulo = greeting_reply(snapshot, customer=customer), "Conversa cordial — orquestrador apresenta o que existe para o cliente"
    else:
        response, titulo = out_of_scope_reply(snapshot, customer=customer), "Fora de escopo — orquestrador orienta com os dados reais do cliente"
    if titulo.startswith("Fora de escopo"):
        timeline.append(TimelineEvent(category="guardrail", title="Guardrail de escopo: pergunta fora do domínio da loja",
                                       result={"blocked": False, "out_of_scope": True,
                                               "reason": state["scope_reason"] or "sem_sinal_de_dominio"}))
    timeline.append(TimelineEvent(category="agent", title=titulo, agent="orchestrator",
                                   collection="orders + invoices + loyalty_accounts + shipments", op="read",
                                   filter={"owner_customer_key": customer["customer_key"]},
                                   result={"sugestoes": [item["topic"] for item in build_suggestions(snapshot)]}))
    await estado.metrics.increment("routing.out_of_scope")
    budget = state["budget"]
    trace_url = await svc._persist_trace(state["conversation_id"], customer, masked, response, timeline, "orchestrator",
                                          svc._usage(budget), (perf_counter() - state["started"]) * 1000, llm_calls=budget.llm_calls)
    await nos_entrada._record_collection_metrics(timeline)
    output = svc._response(budget, conversation_id=state["conversation_id"], response=response, active_agent="orchestrator",
                            route_source="fallback", cache_hit=False, timeline=timeline, usage=svc._usage(budget),
                            suggestions=build_suggestions(snapshot), langfuse_trace_url=trace_url)
    return {"output": output}


TOPIC_BY_AGENT = {
    "order_agent": "order", "billing_agent": "invoice", "logistics_agent": "shipment",
    "loyalty_agent": "loyalty", "product_agent": "product", "warranty_agent": "order",
}


async def _next_steps(store, customer, *, covered):
    try:
        snapshot = await customer_snapshot(store, customer)
        return build_suggestions(snapshot, exclude=covered)
    except Exception:  # noqa: BLE001 — enfeite útil, nunca caminho crítico
        return []


async def n_cache_lookup(state: estado.TurnState, config) -> dict:
    svc = estado._svc(config)
    decision, customer, registry = state["decision"], state["customer"], state["registry"]
    target = decision.target_agent or "order_agent"
    route_source = decision.source
    from ..agents import RUNNERS
    from ..orchestration import FALLBACK_AGENTS
    if target not in registry:
        target = FALLBACK_AGENTS.get(target, "order_agent")
        if target not in registry:
            target = next((key for key in RUNNERS if key in registry), "order_agent")
        route_source = "fallback"
    timeline = state["timeline"]
    timeline.append(TimelineEvent(category="agent", title="Roteamento inicial", agent=target,
                                   collection="multiagent_brain.routing_rules" if decision.source == "rules" else "multiagent_brain.agent_registry",
                                   op="read", filter={"intent": decision.intent},
                                   result={"target_agent": target, "source": route_source, "confidence": decision.confidence}))
    if target == "product_agent" and await active_budget(svc.store, customer["customer_key"]) is not None:
        from ..cascade import CascadeResult
        cascade = CascadeResult(hit=False, personal_reason="orcamento")
    else:
        cascade = await cascade_lookup(svc.store, target=target, area=customer["area"], customer_key=customer["customer_key"],
                                        session_id=state["conversation_id"], message=state["masked"])
    return {"target": target, "route_source": route_source, "cascade": cascade, "timeline": timeline}


def _route_after_cache(state: estado.TurnState) -> str:
    return "cache_hit" if state["cascade"].hit else "handoff_chain"


async def n_cache_hit(state: estado.TurnState, config) -> dict:
    svc = estado._svc(config)
    cascade, target, timeline = state["cascade"], state["target"], state["timeline"]
    customer, budget = state["customer"], state["budget"]
    await estado.metrics.increment(f"agent.{target}.cache_hits")
    await estado.metrics.increment(f"cache.hits.{cascade.fonte}")
    await estado.metrics.increment("tokens.economizados", cascade.tokens_economizados)
    timeline.append(TimelineEvent(category="cache", title=f"Cascata semântica: HIT ({cascade.fonte})", agent=target,
                                   collection="short_term_memory" if cascade.fonte == "curto_prazo" else "semantic_cache",
                                   op="vectorSearch", filter={"session_id": state["conversation_id"], "agent": target},
                                   result={"hit": True, "fonte": cascade.fonte, "score": cascade.score,
                                           "classifier_score": (cascade.classifier or {}).get("score")}))
    response = cascade.answer or ""
    cached_active_agent = cascade.active_agent or target
    cached_timeline = timeline + [TimelineEvent(**{**event, "replayed": True}) for event in cascade.timeline]
    await cascade_store_short_term(svc.store, target=target, area=customer["area"], customer_key=customer["customer_key"],
                                    session_id=state["conversation_id"], message=state["masked"], answer=response,
                                    timeline=cascade.timeline or [], active_agent=cached_active_agent)
    await svc._update_conversation(state["conversation_id"], customer, state["masked"], response, cached_active_agent, [], cached_timeline)
    trace_url = await svc._persist_trace(state["conversation_id"], customer, state["masked"], response, cached_timeline,
                                          cached_active_agent, svc._usage(budget), (perf_counter() - state["started"]) * 1000,
                                          llm_calls=budget.llm_calls)
    await nos_entrada._record_collection_metrics(cached_timeline)
    output = svc._response(budget, conversation_id=state["conversation_id"], response=response, active_agent=cached_active_agent,
                            route_source=state["route_source"], cache_hit=True, cache_source=cascade.fonte,
                            tokens_economizados=cascade.tokens_economizados, timeline=cached_timeline, usage=svc._usage(budget),
                            suggestions=await _next_steps(svc.store, customer, covered={TOPIC_BY_AGENT.get(cached_active_agent, "")}),
                            langfuse_trace_url=trace_url)
    return {"output": output}


async def _confirmed_out_of_scope(store, sentences: list[str]) -> list[str]:
    """A lista de palavras propõe as frases "alheias"; o embedding (ADR-004) confirma. Só sai como "isso foge" a frase
    com veredito `out` DECISIVO: continuação curta do mesmo assunto ("quantos dias faltam?", "quando chega?") mede
    `in`/`unsure` e era anexada como fora de escopo logo depois de a resposta tê-la respondido. Sem veredito real
    (DEMO_MODE, índice ausente, erro) vale a lista de palavras, como antes."""
    from .. import scope_classifier
    confirmed = []
    for sentence in sentences:
        try:
            verdict = await scope_classifier.classify(store, sentence)
        except Exception:  # noqa: BLE001 — classificador nunca derruba o turno
            verdict = None
        real = verdict is not None and verdict.get("method") == "vector" and not verdict.get("error")
        if not real or verdict["scope"] == "out":
            confirmed.append(sentence)
    return confirmed
