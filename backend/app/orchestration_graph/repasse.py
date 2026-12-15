"""Registro de handoff, companheiros em paralelo, rota pós-salto e avanço."""

from __future__ import annotations

from .. import chaos, observability, resilience
from ..database import utcnow
from ..models import TimelineEvent

from . import estado

async def _record_handoff(svc, state, update, current, destination, reason, task, is_revisit, visit_counts):
    customer, conversation_id, timeline = state["customer"], state["conversation_id"], update["timeline"]
    handoff = {"conversation_id": conversation_id, "customer_key": customer["customer_key"], "from_agent": current,
               "to_agent": destination, "reason": reason, "at": utcnow()}
    if task:
        handoff["task"] = task[:300]
    with observability.span("handoff", **{"handoff.from": current, "handoff.to": destination,
                                           "conversation_id": conversation_id, "handoff.reason": reason or ""}):
        await svc.store.insert_one("agent_handoffs", handoff)
    timeline.append(TimelineEvent(category="handoff", title="Retorno controlado" if is_revisit else "Handoff explícito",
                                   agent=current, collection="agent_handoffs", op="write", filter={"conversation_id": conversation_id},
                                   result={"to_agent": destination, "revisit": is_revisit, "task": task}, reason=reason))
    await estado.metrics.increment(f"agent.{current}.handoffs")
    if is_revisit:
        await estado.metrics.increment("coordination.revisits")
    tail = list(update.get("tail_notes", []))
    if chaos.enabled():
        try:
            await chaos.hook("handoff", name=f"{current}->{destination}", phase="between_handoffs")
        except Exception as exc:  # noqa: BLE001
            if not resilience.graceful_degradation():
                raise
            tail.append(resilience.degraded_reply(destination))
            timeline.append(TimelineEvent(category="handoff", title="Handoff degradado (falha contida pelo supervisor)",
                                           agent=current, result={"error_type": type(exc).__name__, "to_agent": destination}))
            return {**update, "tail_notes": tail, "timeline": timeline}
    visit_counts[destination] = visit_counts.get(destination, 0) + 1
    handoffs, path = [*state["handoff_chain"], handoff], [*state["handoff_path"], destination]
    companions = _parallel_companions(state, current, destination, visit_counts)
    if companions:
        timeline.append(TimelineEvent(category="fanout", agent="orchestrator", collection="multiagent_brain.routing_rules",
                                       title="Despacho paralelo do plano: passos de leitura independentes rodam juntos",
                                       result={"agents": [destination, *[c["agent"] for c in companions]],
                                               "reason": "sem dependência pendente e sem escrita"}))
        for companion in companions:
            extra = {"conversation_id": conversation_id, "customer_key": customer["customer_key"], "from_agent": current,
                     "to_agent": companion["agent"], "reason": "plano do turno (em paralelo)", "at": utcnow()}
            if companion.get("task"):
                extra["task"] = companion["task"][:300]
            await svc.store.insert_one("agent_handoffs", extra)
            timeline.append(TimelineEvent(category="handoff", title="Handoff explícito (em paralelo)", agent=current,
                                           collection="agent_handoffs", op="write", filter={"conversation_id": conversation_id},
                                           result={"to_agent": companion["agent"], "revisit": False,
                                                   "task": companion.get("task"), "parallel": True},
                                           reason="plano do turno (em paralelo)"))
            visit_counts[companion["agent"]] = visit_counts.get(companion["agent"], 0) + 1
            handoffs.append(extra)
            path.append(companion["agent"])
        await estado.metrics.increment("coordination.parallel_steps", len(companions))
    return {**update, "timeline": timeline, "tail_notes": tail, "visit_counts": visit_counts,
            "handoff_chain": handoffs, "handoff_path": path, "next_companions": companions,
            "next_agent": destination, "next_task": task, "hop": state["hop"] + 1}


MAX_PARALLEL = 3


def _parallel_companions(state: estado.TurnState, current: str, destination: str, visit_counts: dict) -> list[dict]:
    """Outros passos do plano que podem rodar JUNTO com `destination`: só leitura (agente que não escreve, ou
    que escreve mas sem pedido de escrita dele na mensagem), ainda não visitados e com as dependências
    (`after`) já atendidas.

    Escrita fica de fora de propósito ("writes stay single-threaded"): a ordem diagnóstico → recomendação →
    troca continua sequencial quando o plano declara a dependência."""
    from ..orchestration import MAX_HOPS, WRITE_EFFECT_AGENTS
    from ..tools import explicit_write_intents, tools_for

    def reads_only(agent: str) -> bool:
        # Agente que PODE escrever entra no paralelo só se o cliente não pediu nenhuma escrita dele nesta
        # mensagem (os mesmos sinais dos portões); no paralelo ele roda com escritas retidas.
        if agent not in WRITE_EFFECT_AGENTS:
            return True
        names = [spec.name for spec in tools_for(state["registry"].get(agent), agent)]
        return not explicit_write_intents(state["masked"], names)

    plan = state.get("plan") or []
    if not plan or not reads_only(destination) or state["hop"] + 2 >= MAX_HOPS:
        return []
    # Concluídos = já rodaram (o destino acabou de ser marcado em visit_counts, mas ainda NÃO rodou).
    done = ({agent for agent, count in visit_counts.items() if count} - {destination}) | {current}
    by_agent = {step["agent"]: step for step in plan}
    if not set(by_agent.get(destination, {}).get("after") or []) <= done:
        return []
    paused = (state.get("pending_action") or {}).get("agent")
    ready = [step for step in plan
             if step["agent"] not in done and step["agent"] != destination and step["agent"] in state["registry"]
             and reads_only(step["agent"]) and step["agent"] != paused
             and set(step.get("after") or []) <= done]
    room = max(0, MAX_HOPS - 2 - state["hop"])
    return [{"agent": step["agent"], "task": step.get("task")} for step in ready[:min(MAX_PARALLEL, room)]]


def _route_after_hop(state: estado.TurnState) -> str:
    if state.get("next_agent"):
        return "advance"
    if state.get("pending_action"):
        return "approval"
    return "consolidate"


async def n_advance(state: estado.TurnState, config) -> dict:
    """Passa o bastão: o destino validado vira o agente corrente, com a tarefa que recebeu."""
    from ..blackboard import safe_task
    companions = [{"agent": c["agent"], "task": safe_task(c.get("task"))} for c in state.get("next_companions") or []]
    return {"current": state["next_agent"], "next_task_in": safe_task(state.get("next_task")), "next_agent": None,
            "parallel_with": companions, "next_companions": []}
