"""n_agent_hop: um salto de agente (execução, ferramentas, retenção de escrita)."""

from __future__ import annotations

import asyncio

from .. import chaos, observability, resilience
from ..budget import BudgetExceeded, estimate_tokens
from ..models import TimelineEvent

from . import cadeia, estado

async def n_agent_hop(state: estado.TurnState, config) -> dict:
    """UM hop da cadeia: um agente (tool calling, ou runner determinístico como fallback), sua entrada no
    quadro e a validação do próximo destino. Cada hop é um super-step com checkpoint no Atlas."""
    svc = estado._svc(config)
    from .. import agent_loop, blackboard, reviews
    from ..agents import RUNNERS, AgentResult
    from ..orchestration import (ALLOWED_REVISITS, FALLBACK_AGENTS, MAX_HOPS, MAX_VISITS_PER_AGENT,
                                 WRITE_EFFECT_AGENTS, _supervisor_state)
    customer, registry, budget = state["customer"], state["registry"], state["budget"]
    masked, conversation_id, decision = state["masked"], state["conversation_id"], state["decision"]
    timeline, responses, tail = state["timeline"], list(state["responses"]), list(state["tail_notes"])
    current, hop = state["current"], state["hop"]
    # Só a execução que recebeu `crash_before_hop` cai; a retomada (`continue_thread`) não o repassa.
    crash_at = config["configurable"].get("crash_before_hop")
    if crash_at is not None and hop == crash_at:
        raise execucao.SimulatedCrash(f"queda simulada antes do hop {hop}")
    out: dict = {"next_agent": None, "next_task": None}
    runner = RUNNERS.get(current)
    if not runner:
        return out
    if state["web_tainted"] and current in WRITE_EFFECT_AGENTS:
        await estado.metrics.increment("web.taint_blocked")
        tail.append("Para eu seguir com a próxima etapa, confirme o pedido numa nova mensagem — neste atendimento "
                    "usei uma fonte externa (web) e, por segurança, não altero nada no mesmo turno.")
        timeline.append(TimelineEvent(category="handoff", title="Etapa com escrita adiada: turno usou busca web",
                                       agent=current, result={"blocked_agent": current, "reason": "web_taint"},
                                       reason="web_taint"))
        return {**out, "tail_notes": tail, "timeline": timeline}
    if current in WRITE_EFFECT_AGENTS and hop > 0:
        live_agent = await svc.store.find_one("agent_registry", {"agent_key": current}, brain=True)
        if not live_agent or not live_agent.get("active", False):
            tail.append(f"O agente de destino ({current}) foi desativado durante o atendimento; "
                        "mantive a orientação já disponível sem processar esta etapa.")
            return {**out, "tail_notes": tail}
    supervisor = _supervisor_state(conversation_id)
    guard = supervisor["guard"]
    for agent_key, intent in state["loop_visits"]:
        guard.visit(agent_key, intent)
    loop_visits = [*state["loop_visits"], [current, decision.intent]]
    if supervisor["graceful"] and guard.visit(current, decision.intent):
        await estado.metrics.increment("supervisor.loop_guard")
        tail.append(resilience.HUMAN_HANDOFF_REPLY)
        timeline.append(TimelineEvent(category="handoff", title="Supervisor interrompeu: laço detectado", agent=current,
                                       result={"loop_on": list(guard.tripped_on or ()), "escalated_to": "humano"},
                                       reason="loop_guard"))
        return {**out, "tail_notes": tail, "timeline": timeline, "loop_visits": loop_visits}
    await estado.metrics.increment(f"agent.{current}.turns")
    touched = dict(state.get("touched") or {})
    conversation = state["conversation"] or {}
    turn_context = {
        "conversation_id": conversation_id,
        "active_order_id": touched.get("order_id") or conversation.get("active_order_id"),
        "active_invoice_id": touched.get("invoice_id") or conversation.get("active_invoice_id"),
        "handoff_path": list(state["handoff_path"]), "visit_counts": dict(state["visit_counts"]),
        "returning_from": state["handoff_path"][-2] if len(state["handoff_path"]) > 1 else None,
        "web_cfg": state.get("web_cfg"),
    }
    board_summary = blackboard.summary_for_prompt(state["board"])
    hint = (state["first_hint"] if hop == 0 else "") + (("\n" + board_summary) if board_summary else "")
    targets = cadeia._handoff_targets(state, current)
    companions = [c for c in (state.get("parallel_with") or []) if c.get("agent") in registry and RUNNERS.get(c["agent"])]

    async def _execute(agent_key: str, task: str | None, *, main: bool, sink: list):
        """Um agente do hop: tool calling, ou o runner determinístico como fallback (com timeout)."""
        doc = registry.get(agent_key)
        agent_runner = RUNNERS[agent_key]
        agent_held = bool(state.get("pending_action")) and agent_key in WRITE_EFFECT_AGENTS

        async def _run_agent():
            await chaos.hook("agent", name=agent_key)
            calls_before = len(budget.llm_calls)
            result = await agent_loop.run_tool_agent(
                ctx_sink=sink,
                store=svc.store, llm=svc.llm, budget=budget, agent_key=agent_key, agent_doc=doc,
                message=masked, customer=customer, conversation_id=conversation_id, turn_context=dict(turn_context),
                task=task, board_summary=board_summary, detected=state["detected"],
                handoff_targets=targets if main else [], hitl_policies=state["hitl_policies"],
                hold_writes=bool(state.get("pending_action")) or bool(companions),
                extra_hint=state["first_hint"] if hop == 0 else "", tainted=state["web_tainted"])
            if result is None and agent_held:
                # Escrita deste turno aguarda aprovação: o runner determinístico (que escreve direto, sem os
                # portões das tools) não roda para um agente que escreve.
                held_event = TimelineEvent(category="agent", agent=agent_key, title="Etapa adiada: escrita aguardando aprovação humana",
                                           result={"held": True})
                return AgentResult("Esta etapa depende da decisão do analista; peça de novo depois dela.", held_event)
            if result is None:
                # Provedor falhou no tool calling (erro/breaker): o template determinístico responde sem pagar
                # o retry de novo na síntese. Sem tentativa (sem modelo, flag desligada): runner normal.
                provider_failed = any(call.get("status") in ("error", "circuit_open")
                                      for call in budget.llm_calls[calls_before:])
                result = await agent_runner(svc.store, masked, customer, None if provider_failed else svc.llm,
                                            budget, doc, hint, dict(turn_context))
            return result

        with observability.span("agent", agent=agent_key, conversation_id=conversation_id, hop=hop,
                                intent=decision.intent, parallel=bool(companions)):
            if not supervisor["graceful"]:
                return await _run_agent()
            return await resilience.run_with_timeout(_run_agent(), supervisor["timeout"])

    ctx_sink: list = []   # o ToolContext do hop, visível mesmo se o timeout cancelar o loop
    main_call = _execute(current, state.get("next_task_in"), main=True, sink=ctx_sink)
    companion_sinks = [[] for _ in companions]
    if companions:
        # Passos de LEITURA do plano sem dependência pendente rodam juntos (asyncio.gather); escrita nunca
        # entra aqui (`_parallel_companions`). Cada um tem seu ToolContext; o quadro recebe uma entrada por agente.
        gathered = await asyncio.gather(
            main_call, *[_execute(c["agent"], c.get("task"), main=False, sink=companion_sinks[i])
                         for i, c in enumerate(companions)], return_exceptions=True)
        main_outcome, companion_outcomes = gathered[0], gathered[1:]
    else:
        try:
            main_outcome = await main_call
        except BudgetExceeded:
            raise
        except Exception as exc:  # noqa: BLE001
            if not supervisor["graceful"]:
                raise
            main_outcome = exc
        companion_outcomes = []
    if isinstance(main_outcome, BudgetExceeded):
        raise main_outcome
    if isinstance(main_outcome, BaseException):
        if not supervisor["graceful"]:
            raise main_outcome
        exc = main_outcome
        await estado.metrics.increment(f"agent.{current}.failures")
        done_writes = [a for a in (ctx_sink[0].actions if ctx_sink else []) if a.get("effect") == "write"]
        if done_writes:
            # A escrita já foi commitada antes da falha/timeout: o cliente PRECISA saber.
            tail.append(" ".join(a.get("summary") or f"Operação {a.get('tool')} concluída." for a in done_writes))
            timeline.extend(ctx_sink[0].events)
        tail.append(resilience.degraded_reply(current))
        timeline.append(TimelineEvent(category="agent", title="Agente degradado (falha contida pelo supervisor)",
                                       agent=current, result={"error_type": type(exc).__name__,
                                                              "timeout_seconds": supervisor["timeout"],
                                                              "writes_before_failure": [a.get("tool") for a in done_writes]}))
        board = state["board"]
        if done_writes:
            entry = blackboard.entry_for(hop, current, state.get("next_task_in"), "degraded", done_writes, "")
            board = [*board, entry]
            await blackboard.append_entry(svc.store, turn_id=state["turn_id"],
                                          customer_key=customer["customer_key"], entry=entry)
        return {**out, "tail_notes": tail, "timeline": timeline, "loop_visits": loop_visits, "board": board,
                "parallel_with": []}
    result = main_outcome
    timeline.append(result.event)
    timeline.extend(result.extra_events)
    responses.append(result.response)
    for event in [result.event, *result.extra_events]:
        if isinstance(event.result, dict) and event.result.get("order_id"):
            touched.setdefault("order_id", event.result["order_id"])
        if isinstance(event.result, dict) and event.result.get("invoice_id"):
            touched.setdefault("invoice_id", event.result["invoice_id"])
    touched.update({k: v for k, v in (result.touched or {}).items() if v})
    web_tainted = state["web_tainted"] or result.tainted or any(
        event.op == "external" for event in [result.event, *result.extra_events])
    try:
        budget.reserve(current, estimate_tokens(result.response))
    except BudgetExceeded:
        # A resposta deste hop já existe (e pode haver escrita feita): esgotar o orçamento aqui encerra a
        # cadeia, não derruba o turno.
        tail.append("Encerrei o atendimento nesta etapa para não passar do orçamento do turno.")
        out["_budget_stop"] = True
    actions = result.actions
    if result.mode == "deterministic":
        # Runner determinístico não registra ações: deriva do que a timeline mostra que ele fez.
        actions = [{"tool": f"{event.collection}.{event.op}", "effect": "write" if event.op == "write" else "read",
                    "summary": event.title} for event in [result.event, *result.extra_events]
                   if event.collection and event.op in ("read", "write", "vectorSearch", "hybridSearch", "graphLookup")]
    entry = blackboard.entry_for(hop, current, state.get("next_task_in"), result.mode, actions,
                                 result.response, result.handoff_to)
    board = [*state["board"], entry]
    await blackboard.append_entry(svc.store, turn_id=state["turn_id"], customer_key=customer["customer_key"], entry=entry)
    timeline.append(TimelineEvent(category="coordination", agent=current, collection="turn_blackboard", op="write",
                                   title=f"Quadro do turno: entrada de {current}", filter={"turn_id": state["turn_id"]},
                                   result={"hop": hop, "mode": result.mode,
                                           "writes": [a.get("tool") for a in result.actions if a.get("effect") == "write"]}))
    for companion, outcome, sink in zip(companions, companion_outcomes, companion_sinks):
        agent_key = companion["agent"]
        if isinstance(outcome, BudgetExceeded) or isinstance(outcome, BaseException):
            await estado.metrics.increment(f"agent.{agent_key}.failures")
            tail.append(resilience.degraded_reply(agent_key))
            timeline.append(TimelineEvent(category="agent", agent=agent_key, title="Agente degradado (falha contida pelo supervisor)",
                                           result={"error_type": type(outcome).__name__, "parallel": True}))
            continue
        await estado.metrics.increment(f"agent.{agent_key}.turns")
        timeline.append(outcome.event)
        timeline.extend(outcome.extra_events)
        responses.append(outcome.response)
        touched.update({k: v for k, v in (outcome.touched or {}).items() if v and k not in touched})
        web_tainted = web_tainted or outcome.tainted or any(
            event.op == "external" for event in [outcome.event, *outcome.extra_events])
        companion_entry = blackboard.entry_for(hop, agent_key, companion.get("task"), outcome.mode, outcome.actions,
                                               outcome.response, None)
        board = [*board, companion_entry]
        await blackboard.append_entry(svc.store, turn_id=state["turn_id"], customer_key=customer["customer_key"],
                                      entry=companion_entry)
        timeline.append(TimelineEvent(category="coordination", agent=agent_key, collection="turn_blackboard", op="write",
                                       title=f"Quadro do turno: entrada de {agent_key} (em paralelo)",
                                       filter={"turn_id": state["turn_id"]},
                                       result={"hop": hop, "mode": outcome.mode, "parallel": True, "writes": []}))
    out["parallel_with"] = []
    update = {**{k: v for k, v in out.items() if k != "_budget_stop"}, "timeline": timeline, "responses": responses,
              "tail_notes": tail, "board": board,
              "web_tainted": web_tainted, "loop_visits": loop_visits, "touched": touched}
    if result.pending_action:
        pending = {**result.pending_action, "hop": hop, "handoff_to": result.handoff_to,
                   "handoff_reason": result.handoff_reason, "task_for_next": result.task_for_next}
        review = await reviews.open_review(
            svc.store, agent=current, action=f"hitl_{pending['tool']}",
            subject_id=str(pending["args"].get("order_id") or pending["args"].get("reward") or customer["customer_key"]),
            customer_key=customer["customer_key"], conversation_id=conversation_id,
            recommended_action="approve", reasoning=pending.get("reason") or "política de aprovação",
            turn_id=state["turn_id"],
            risk_factors=[pending.get("policy_id") or "hitl"],
            evidence={"tool": pending["tool"], "args": pending["args"], "facts": pending.get("facts"),
                      "thread_id": state["thread_id"], "turn_id": state["turn_id"],
                      "kind": "hitl_interrupt"})
        pending["review_id"] = (review or {}).get("review_id")
        from ..agent_loop import pending_text
        paused_text = pending_text(pending)
        responses[-1] = paused_text
        board[-1] = {**board[-1], "answer": paused_text}
        update["responses"], update["board"] = responses, board
        timeline.append(TimelineEvent(category="agent", agent=current, collection="pending_reviews", op="write",
                                       title="Escrita pausada: aguarda aprovação humana (interrupt no checkpoint)",
                                       filter={"review_id": pending["review_id"]},
                                       result={"tool": pending["tool"], "args": pending["args"],
                                               "policy": pending.get("policy_id"), "review_id": pending["review_id"]},
                                       reason=pending.get("reason")))
        await blackboard.set_status(svc.store, turn_id=state["turn_id"], customer_key=customer["customer_key"],
                                    status="awaiting_approval", extra={"review_id": pending["review_id"]})
        # A cadeia SEGUE os passos pendentes (leituras: entrega, fatura...) com escritas retidas; a pausa
        # acontece antes da consolidação, para a resposta da pausa já cobrir o resto do pedido.
        update["pending_action"] = pending
    if hop == MAX_HOPS - 1 or out.get("_budget_stop"):
        update.pop("_budget_stop", None)
        return update
    handoff_to, reason, task = result.handoff_to, result.handoff_reason, result.task_for_next
    pending_steps = [s for s in state.get("plan") or [] if s["agent"] in registry
                     and state["visit_counts"].get(s["agent"], 0) == 0 and s["agent"] != current]
    if handoff_to and pending_steps and handoff_to != pending_steps[0]["agent"] \
            and handoff_to in {s["agent"] for s in pending_steps}:
        # O plano do orquestrador define a ORDEM (diagnóstico → recomendação → troca); a transferência do
        # agente só escolhe destino fora do plano. Medido: o suporte pulava o produto e ia direto à troca.
        handoff_to, reason, task = pending_steps[0]["agent"], f"plano do turno: {pending_steps[0]['task']}", None
    if not handoff_to:
        # Cobertura garantida pelo servidor: o agente terminou sem transferir, mas o plano tem passo pendente.
        step = next((s for s in state.get("plan") or [] if s["agent"] in registry
                     and state["visit_counts"].get(s["agent"], 0) == 0 and s["agent"] != current), None)
        if not step:
            return update
        handoff_to, reason, task = step["agent"], f"plano do turno: {step['task']}", step["task"]
    destination = handoff_to
    pending_now = update.get("pending_action") or state.get("pending_action")
    if pending_now and destination == pending_now.get("agent"):
        # Voltar ao agente cuja escrita está pausada só repetiria o pedido (e seria recusado): a cadeia segue
        # para a consolidação; a decisão do analista conclui a etapa.
        return update
    if destination not in registry:
        destination = FALLBACK_AGENTS.get(destination, state["target"])
    visit_counts = dict(state["visit_counts"])
    is_revisit = visit_counts.get(destination, 0) > 0
    revisit_allowed = ((current, destination) in ALLOWED_REVISITS and visit_counts.get(destination, 0) < MAX_VISITS_PER_AGENT)
    if destination == current or (is_revisit and not revisit_allowed):
        tail.append("O agente de destino está desativado ou já atuou neste turno; mantive a orientação disponível sem criar um handoff circular.")
        return {**update, "tail_notes": tail}
    # A tarefa do plano (visão do pedido inteiro, feita pelo orquestrador) vale mais que a da transferência.
    planned = next((s["task"] for s in state.get("plan") or [] if s["agent"] == destination and s.get("task")), None)
    task = planned or task
    return await repasse._record_handoff(svc, state, update, current, destination, reason,
                                 task or reason, is_revisit, visit_counts)


# Módulos posteriores na ordem do pacote: importados no fim (uso só em tempo de chamada).
from . import execucao, repasse  # noqa: E402
