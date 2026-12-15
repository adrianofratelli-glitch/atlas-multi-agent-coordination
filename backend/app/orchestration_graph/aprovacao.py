"""Aprovação humana (HITL), aplicação da decisão, consolidação e finalização."""

from __future__ import annotations

from time import perf_counter

from ..cascade import GLOBAL_CACHE_INTENTS, cascade_store_episode, cascade_store_turn
from ..database import utcnow
from ..guardrails import check_output
from ..models import TimelineEvent
from ..router import out_of_scope_sentences

from . import estado, nos_decisao, nos_entrada

async def n_approval(state: estado.TurnState, config) -> dict:
    """Pausa real (LangGraph `interrupt`): o turno para aqui, com o estado no checkpoint do Atlas.

    Este nó NÃO tem efeito colateral — na retomada ele roda de novo do início. A escrita aprovada fica
    no nó seguinte (`apply_approved`), que um checkpoint separa desta pausa."""
    from langgraph.types import interrupt
    from ..reviews import REVIEWS_COLLECTION
    pending = state["pending_action"]
    # O analista pode decidir ANTES de a cadeia chegar aqui (a revisão abre no hop; os passos de leitura do
    # plano ainda rodam). Leitura sem efeito colateral: decisão já gravada → segue sem pausar.
    review = await estado._svc(config).store.find_one(REVIEWS_COLLECTION, {
        "review_id": pending.get("review_id"), "customer_key": state["customer"]["customer_key"]}) or {}
    if review.get("status") == "resolved":
        return {"approval_decision": decision_from_review(review)}
    decision = interrupt({"review_id": pending.get("review_id"), "tool": pending["tool"], "args": pending["args"],
                          "agent": pending["agent"], "reason": pending.get("reason")})
    return {"approval_decision": decision if isinstance(decision, dict) else {"approved": False}}


APPROVING_DECISIONS = ("approve", "approve_replacement", "refund")


def decision_from_review(review: dict) -> dict:
    return {"approved": review.get("human_decision") in APPROVING_DECISIONS,
            "resolved_by": review.get("resolved_by"), "note": review.get("note", "")}


async def n_apply_approved(state: estado.TurnState, config) -> dict:
    """Executa a escrita aprovada uma única vez, pelo MESMO executor da tool (mesmos portões).

    Idempotência: a revisão ganha `applied_at` depois da escrita; se este nó rodar de novo (falha depois
    da escrita, `continue_thread`), ele não escreve outra vez."""
    from .. import blackboard, tools as tools_module
    from ..reviews import REVIEWS_COLLECTION
    svc = estado._svc(config)
    pending, decision = state["pending_action"], state.get("approval_decision") or {}
    customer, timeline = state["customer"], state["timeline"]
    approved = bool(decision.get("approved"))
    responses = list(state["responses"])
    review = await svc.store.find_one(REVIEWS_COLLECTION, {"review_id": pending.get("review_id"),
                                                           "customer_key": customer["customer_key"]}) or {}
    actions: list[dict] = []
    if approved and review.get("applied_at"):
        text = "Aprovado por um analista. A operação já tinha sido concluída."
    elif approved:
        ctx = tools_module.ToolContext(
            store=svc.store, customer=customer, message=state["masked"], conversation_id=state["conversation_id"],
            agent_key=pending["agent"], agent_doc=state["registry"].get(pending["agent"]),
            turn_context={"conversation_id": state["conversation_id"],
                          "active_order_id": (state.get("touched") or {}).get("order_id"),
                          "web_cfg": state.get("web_cfg")},
            hitl_policies=state["hitl_policies"], approved_action={"tool": pending["tool"]})
        result = await tools_module.execute(ctx, pending["tool"], pending["args"])
        if result.is_error and str((result.content or {}).get("erro", "")).startswith("falha ao executar"):
            # Falha transitória da escrita: o nó falha e fica retomável (`/continue`); `applied_at` não foi gravado.
            raise RuntimeError(f"escrita aprovada falhou: {pending['tool']}")
        timeline.extend(ctx.events)
        if not result.is_error and pending.get("review_id"):
            await svc.store.update_one(REVIEWS_COLLECTION, {"review_id": pending["review_id"]},
                                       {"$set": {"applied_at": utcnow()}})
        summary = (result.content or {}).get("resumo") if isinstance(result.content, dict) else None
        text = ("Aprovado por um analista. " + (summary or "A operação foi concluída.")) if not result.is_error else (
            "A aprovação foi registrada, mas a operação não pôde ser concluída agora; o caso segue com o analista.")
        actions = ctx.actions
    else:
        text = "Um analista revisou e não aprovou esta operação. Nada foi alterado."
    timeline.append(TimelineEvent(category="agent", agent=pending["agent"], collection="pending_reviews", op="read",
                                   title="Turno retomado do checkpoint após decisão humana",
                                   filter={"review_id": pending.get("review_id")},
                                   result={"approved": approved, "tool": pending["tool"]}))
    entry = blackboard.entry_for(pending["hop"], pending["agent"], "decisão humana", "human_in_the_loop", actions, text)
    await blackboard.append_entry(svc.store, turn_id=state["turn_id"], customer_key=customer["customer_key"], entry=entry)
    board = [{**item, "answer": text, "actions": entry["actions"]} if item.get("hop") == pending["hop"] else item
             for item in state["board"]] or [entry]
    # A cadeia já rodou os passos restantes antes da pausa: daqui vai direto à consolidação.
    return {"responses": responses, "board": board, "timeline": timeline, "pending_action": None,
            "resumed": True, "next_agent": None}


async def n_consolidate(state: estado.TurnState, config) -> dict:
    svc = estado._svc(config)
    from .. import blackboard, consolidate as consolidate_module
    entries = state["board"]
    response, event = await consolidate_module.consolidate(
        llm=svc.llm, budget=state["budget"], orchestrator_doc=state["registry"].get("orchestrator"),
        message=state["masked"], entries=entries, tail=state["tail_notes"])
    if not entries and not response:
        response = "\n\n".join(state["responses"] + state["tail_notes"])
    timeline = state["timeline"]
    timeline.append(event)
    await blackboard.set_status(svc.store, turn_id=state["turn_id"], customer_key=state["customer"]["customer_key"],
                                status="consolidated", extra={"final_response": response[:4000]})
    return {"final_response": response or "Não foi possível concluir o atendimento com segurança.", "timeline": timeline}


async def n_finalize(state: estado.TurnState, config) -> dict:
    """Guardrail de saída, cascata de cache, memória, conversa e trace — o fim do caminho caro."""
    svc = estado._svc(config)
    customer, budget, masked = state["customer"], state["budget"], state["masked"]
    conversation_id, decision, target = state["conversation_id"], state["decision"], state["target"]
    timeline, current = state["timeline"], state["current"]
    response = state["final_response"]
    # Citar a fonte externa é regra do SERVIDOR (ADR-005): se a resposta final não trouxe o link, ele entra aqui.
    external_sources = [src for event in timeline if event.op == "external" and isinstance(event.result, dict)
                        for src in (event.result.get("sources") or [])]
    if external_sources and "http" not in response:
        response += "\n\nFontes consultadas: " + " · ".join(dict.fromkeys(external_sources[:2]))
    left_out = await nos_decisao._confirmed_out_of_scope(svc.store, out_of_scope_sentences(masked))
    if left_out and state["responses"]:
        response += "\n\n" + " ".join(f"Sobre “{sentence}”: isso foge do que eu resolvo por aqui, então segui só com o restante." for sentence in left_out)
    output_guardrail = await check_output(svc.store, response, customer)
    timeline.append(TimelineEvent(category="guardrail", title="Guardrail de saída", result={"blocked": output_guardrail.blocked}))
    if output_guardrail.blocked:
        response = "A resposta foi retida pela política de segurança."
    turn_tail = timeline[state["tail_start"]:]
    handoff_chain = state["handoff_chain"]
    cache_eligible = (
        decision.intent in GLOBAL_CACHE_INTENTS and not state["written_facts"] and not left_out
        and all(event.category != "memory" for event in turn_tail) and not handoff_chain and current == target
        # Escrita de coordenação (quadro do turno) não é efeito de negócio: não tira a resposta do cache.
        and all(event.op not in ("write", "external") for event in turn_tail if event.category != "coordination")
        and not state.get("resumed")
    )
    await cascade_store_turn(svc.store, target=target, area=customer["area"], customer_key=customer["customer_key"],
                              session_id=conversation_id, intent=decision.intent, message=masked, answer=response,
                              timeline=[event.model_dump(mode="json") for event in turn_tail], active_agent=current,
                              cache_eligible=cache_eligible)
    await cascade_store_episode(svc.store, customer_key=customer["customer_key"], intent=decision.intent, agent=current)
    timeline.append(TimelineEvent(category="memory", title="Episódio gravado em memória de longo prazo", agent=current,
                                   collection="long_term_memory", op="write", filter={"customer_key": customer["customer_key"]}, result={}))
    await svc._update_conversation(conversation_id, customer, None if state.get("resumed") else masked, response, current,
                                   handoff_chain, timeline)
    usage = {**budget.used_by_agent, "total": budget.total_used, "cache_read": budget.cache_read_tokens, "cache_write": budget.cache_write_tokens}
    await estado.metrics.increment("tokens.total", budget.total_used)
    await estado.metrics.increment("cache.misses")
    trace_url = await svc._persist_trace(conversation_id, customer, masked, response, timeline, current, usage,
                                          (perf_counter() - state["started"]) * 1000, llm_calls=budget.llm_calls)
    await nos_entrada._record_collection_metrics(timeline)
    suggestions = await nos_decisao._next_steps(svc.store, customer, covered={nos_decisao.TOPIC_BY_AGENT.get(current, "")})
    output = svc._response(budget, conversation_id=conversation_id, response=response, active_agent=current,
                            route_source=state["route_source"], cache_hit=False, cache_source=None, tokens_economizados=0,
                            timeline=timeline, usage=usage, suggestions=suggestions, langfuse_trace_url=trace_url,
                            turn_id=state["turn_id"], agent_path=list(state["handoff_path"]))
    return {"output": output}
