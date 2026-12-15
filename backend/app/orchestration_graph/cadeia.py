"""Preparação da cadeia de agentes, lote de abertura e alvos de handoff."""

from __future__ import annotations

from ..budget import estimate_tokens
from ..cascade import cascade_long_term_context
from ..database import utcnow
from ..models import TimelineEvent

from . import estado

async def n_chain_prepare(state: estado.TurnState, config) -> dict:
    """Início do caminho caro (MISS de cache): contexto de longo prazo, quadro do turno e estado da cadeia."""
    svc = estado._svc(config)
    from .. import blackboard, hitl
    from ..router import matched_agents
    customer, conversation = state["customer"], state["conversation"]
    masked, conversation_id = state["masked"], state["conversation_id"]
    target, cascade, timeline = state["target"], state["cascade"], state["timeline"]
    timeline.append(TimelineEvent(category="cache", title="Cascata semântica: MISS (curto prazo + cache global)", agent=target,
                                   collection="short_term_memory", op="vectorSearch",
                                   filter={"session_id": conversation_id, "agent": target},
                                   result={"hit": False, **({"personal": cascade.personal_reason, "classifier": cascade.classifier}
                                                             if cascade.personal_reason else {})}))
    long_term = await cascade_long_term_context(svc.store, customer_key=customer["customer_key"], message=masked)
    if long_term:
        timeline.append(TimelineEvent(category="memory", title="Memória de longo prazo recuperada (contexto pro prompt)", agent=target,
                                       collection="long_term_memory", op="vectorSearch",
                                       filter={"customer_key": customer["customer_key"]}, result={"count": len(long_term)}))
    tail_start = len(timeline)
    long_term_hint = (
        " Contexto de longo prazo sobre este cliente (memória semântica/episódica, não é resposta pronta, "
        "use só como pano de fundo): " + " | ".join(str(item.get("text", "")) for item in long_term)
    ) if long_term else ""
    recent_turns = (conversation or {}).get("turns", [])[-6:]
    history_hint = (
        " Histórico real desta conversa até agora, na ordem em que aconteceu (se o cliente perguntar "
        "o que ele já disse/perguntou antes, responda com base nisso, nunca diga que não tem registro): "
        + " | ".join(f"{item['role']}: {item['content']}" for item in recent_turns)
    ) if recent_turns else ""
    state["budget"].reserve(target, estimate_tokens(masked))
    rules = await svc.store.find_many("routing_rules", {}, brain=True, limit=100)
    detected = {key: words for key, words in matched_agents(masked, rules).items() if key in state["registry"]}
    turn_id = blackboard.new_turn_id()
    await blackboard.open_board(svc.store, turn_id=turn_id, conversation_id=conversation_id,
                                customer_key=customer["customer_key"], message=masked, detected=detected)
    timeline.append(TimelineEvent(category="coordination", title="Quadro do turno aberto (blackboard)", agent="orchestrator",
                                   collection="turn_blackboard", op="write", filter={"turn_id": turn_id},
                                   result={"detected_specialties": detected}))
    from .. import planner
    from ..agent_loop import AGENT_LABELS, tool_calling_enabled
    from ..agents import RUNNERS
    from ..orchestration import MAX_HOPS
    plan: list[dict] = []
    if tool_calling_enabled() and planner.should_plan(masked, detected):
        plan, plan_event = await planner.plan_turn(
            llm=svc.llm, budget=state["budget"], orchestrator_doc=state["registry"].get("orchestrator"),
            message=masked, first_agent=target, available=[key for key in RUNNERS if key in state["registry"]],
            labels=AGENT_LABELS, max_steps=MAX_HOPS)
        if plan_event:
            timeline.append(plan_event)
            await blackboard.set_status(svc.store, turn_id=turn_id, customer_key=customer["customer_key"],
                                        status="open", extra={"plan": plan})
    return {
        "timeline": timeline, "tail_start": tail_start, "first_hint": history_hint + long_term_hint,
        "current": target, "hop": 0,
        "responses": [], "tail_notes": [], "board": [], "web_tainted": False,
        "loop_visits": [], "next_agent": None, "next_task": None, "pending_action": None,
        "turn_id": turn_id, "detected": detected, "hitl_policies": await hitl.load_policies(svc.store),
        "touched": {}, "plan": plan,
        "next_task_in": (plan[0]["task"] if plan and plan[0]["agent"] == target else None),
        **(await _opening_batch(svc, state, timeline, plan, target, turn_id)),
    }


async def _opening_batch(svc, state: estado.TurnState, timeline: list, plan: list, target: str, turn_id: str) -> dict:
    """Passos do plano sem dependência nenhuma rodam JÁ no 1º hop, junto com o agente da rota determinística
    (que continua abrindo a cadeia). Mesmas regras de `_parallel_companions` (só leitura, sem pedido de escrita)."""
    if not plan:
        return {"visit_counts": {target: 1}, "handoff_path": [target], "handoff_chain": [], "parallel_with": []}
    probe = {**state, "plan": plan, "hop": 0, "pending_action": None}
    visit_counts = {target: 1}
    companions = repasse._parallel_companions(probe, "orchestrator", target, visit_counts)
    if not companions:
        return {"visit_counts": visit_counts, "handoff_path": [target], "handoff_chain": [], "parallel_with": []}
    customer, conversation_id = state["customer"], state["conversation_id"]
    timeline.append(TimelineEvent(category="fanout", agent="orchestrator", collection="multiagent_brain.routing_rules",
                                   title="Despacho paralelo do plano: passos de leitura independentes rodam juntos",
                                   result={"agents": [target, *[c["agent"] for c in companions]],
                                           "reason": "sem dependência pendente e sem escrita"}))
    handoffs, path = [], [target]
    for companion in companions:
        doc = {"conversation_id": conversation_id, "customer_key": customer["customer_key"], "from_agent": "orchestrator",
               "to_agent": companion["agent"], "reason": "plano do turno (em paralelo)", "at": utcnow()}
        if companion.get("task"):
            doc["task"] = companion["task"][:300]
        await svc.store.insert_one("agent_handoffs", doc)
        timeline.append(TimelineEvent(category="handoff", title="Handoff explícito (em paralelo)", agent="orchestrator",
                                       collection="agent_handoffs", op="write", filter={"conversation_id": conversation_id},
                                       result={"to_agent": companion["agent"], "revisit": False,
                                               "task": companion.get("task"), "parallel": True},
                                       reason="plano do turno (em paralelo)"))
        visit_counts[companion["agent"]] = 1
        handoffs.append(doc)
        path.append(companion["agent"])
    await estado.metrics.increment("coordination.parallel_steps", len(companions))
    from ..blackboard import safe_task
    return {"visit_counts": visit_counts, "handoff_path": path, "handoff_chain": handoffs,
            "parallel_with": [{"agent": c["agent"], "task": safe_task(c.get("task"))} for c in companions]}


def _handoff_targets(state: estado.TurnState, current: str) -> list[str]:
    from ..agents import RUNNERS
    from ..orchestration import ALLOWED_REVISITS, MAX_HOPS, MAX_VISITS_PER_AGENT
    if state["hop"] >= MAX_HOPS - 1:
        return []
    visits = state["visit_counts"]
    paused_agent = (state.get("pending_action") or {}).get("agent")
    return [key for key in RUNNERS if key in state["registry"] and key != current and key != paused_agent and (
        visits.get(key, 0) == 0 or ((current, key) in ALLOWED_REVISITS and visits.get(key, 0) < MAX_VISITS_PER_AGENT))]


# Módulos posteriores na ordem do pacote: importados no fim (uso só em tempo de chamada).
from . import repasse  # noqa: E402
