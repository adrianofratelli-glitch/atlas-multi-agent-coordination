"""Montagem do grafo e checkpoint (serializer), run_turn, resume e continuação."""

from __future__ import annotations

import uuid
from time import perf_counter

from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.mongodb import MongoDBSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, StateGraph
from pymongo import MongoClient as SyncMongoClient
from ..models import ChatResponse

from . import aprovacao, cadeia, estado, nos_decisao, nos_entrada, repasse, salto

class SimulatedCrash(RuntimeError):
    """Queda injetada pela demo de retomada (`POST /api/demo/crash-resume`)."""


_GRAPH = None
_CHECKPOINT_CLIENT: SyncMongoClient | None = None


CHECKPOINT_TTL_SECONDS = 86400  # mesmo TTL de agent_conversations (database.py)


def _build_graph(settings):
    builder = StateGraph(estado.TurnState)
    builder.add_node("ingest", nos_entrada.n_ingest)
    builder.add_node("guardrail", nos_entrada.n_guardrail)
    builder.add_node("blocked", nos_entrada.n_blocked)
    builder.add_node("memory_extract", nos_entrada.n_memory_extract)
    builder.add_node("fanout_check", nos_entrada.n_fanout_check)
    builder.add_node("fanout", nos_entrada.n_fanout)
    builder.add_node("decide", nos_decisao.n_decide)
    builder.add_node("out_of_scope", nos_decisao.n_out_of_scope)
    builder.add_node("cache_lookup", nos_decisao.n_cache_lookup)
    builder.add_node("cache_hit", nos_decisao.n_cache_hit)
    builder.add_node("chain_prepare", cadeia.n_chain_prepare)
    builder.add_node("agent_hop", salto.n_agent_hop)
    builder.add_node("advance", repasse.n_advance)
    builder.add_node("approval", aprovacao.n_approval)
    builder.add_node("apply_approved", aprovacao.n_apply_approved)
    builder.add_node("consolidate", aprovacao.n_consolidate)
    builder.add_node("finalize", aprovacao.n_finalize)

    builder.set_entry_point("ingest")
    builder.add_edge("ingest", "guardrail")
    builder.add_conditional_edges("guardrail", nos_entrada._route_after_guardrail, {"blocked": "blocked", "memory_extract": "memory_extract"})
    builder.add_edge("memory_extract", "fanout_check")
    builder.add_conditional_edges("fanout_check", nos_entrada._route_after_fanout_check, {"fanout": "fanout", "decide": "decide"})
    builder.add_conditional_edges("decide", nos_decisao._route_after_decide, {"out_of_scope": "out_of_scope", "cache_lookup": "cache_lookup"})
    builder.add_conditional_edges("cache_lookup", nos_decisao._route_after_cache, {"cache_hit": "cache_hit", "handoff_chain": "chain_prepare"})
    builder.add_edge("chain_prepare", "agent_hop")
    builder.add_conditional_edges("agent_hop", repasse._route_after_hop,
                                  {"approval": "approval", "advance": "advance", "consolidate": "consolidate"})
    builder.add_edge("advance", "agent_hop")
    builder.add_edge("approval", "apply_approved")
    builder.add_edge("apply_approved", "consolidate")
    builder.add_edge("consolidate", "finalize")
    for terminal in ("blocked", "fanout", "out_of_scope", "cache_hit", "finalize"):
        builder.add_edge(terminal, END)

    global _CHECKPOINT_CLIENT
    if settings.demo_mode or not settings.mongodb_uri:
        # DEMO_MODE roda sem Atlas de verdade (DataStore vira o backend em memória —
        # ver app/database.py); o checkpointer segue o mesmo toggle, senão a suíte
        # offline e o CI travam tentando abrir um MongoClient contra uma URI vazia.
        checkpointer = MemorySaver()
    else:
        _CHECKPOINT_CLIENT = SyncMongoClient(settings.mongodb_uri)
        # Tipos próprios da app que acabam dentro do estado do grafo (RouteDecision,
        # CascadeResult, TurnBudget, TimelineEvent, ChatResponse) — sem isso o
        # serializador ainda funciona hoje (cai para pickle com um aviso), mas já
        # avisa que uma versão futura do LangGraph vai bloquear o que não estiver
        # nesta lista. Documentos crus do Mongo (customer/registry/conversation)
        # NÃO entram aqui: `_no_id` os limpa antes, porque ObjectId não tem esse
        # fallback — quebra o `put()` do checkpoint na hora, depois do nó já ter
        # gravado no banco de verdade (achado pelo cenário de caos `crash_resume`).
        # (módulo, classe): o LangGraph atual só aceita pares. Com nomes de módulo soltos tudo era bloqueado
        # e voltava como dict na retomada (achado ao retomar um interrupt do HITL contra o Atlas; o
        # MemorySaver do DEMO_MODE não serializa e escondia o bug).
        serde = JsonPlusSerializer(allowed_msgpack_modules=[
            ("app.router", "RouteDecision"), ("app.cascade", "CascadeResult"), ("app.budget", "TurnBudget"),
            ("app.models", "TimelineEvent"), ("app.models", "ChatResponse"), ("app.models", "Suggestion"),
        ])
        # TTL igual ao de `agent_conversations` (1 dia): sem ele os checkpoints viviam para sempre
        # depois que a conversa expirava (medido na demo: 977 checkpoints e 4.498 writes, 0 conversas).
        checkpointer = MongoDBSaver(
            _CHECKPOINT_CLIENT, db_name=settings.mongodb_db,
            checkpoint_collection_name="langgraph_checkpoints",
            writes_collection_name="langgraph_checkpoint_writes",
            serde=serde, ttl=CHECKPOINT_TTL_SECONDS,
        )
    return builder.compile(checkpointer=checkpointer)


def get_graph(settings):
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = _build_graph(settings)
    return _GRAPH


def checkpoint_thread_id(customer: dict, conversation_id: str, turn_key: str | None = None) -> str:
    """`<customer_key>:<conversation_id>:<turno>` — uma thread por TURNO.

    Prefixo do cliente: id de conversa alheio cai numa thread do próprio cliente. Sufixo do turno
    (achado na revisão de 2026-11-12): com uma thread por conversa, um turno novo recomeçava do START
    sobre o estado do anterior (`resumed`, `pending_action`) e descartava um interrupt pendente; aprovar
    a revisão R1 retomava a pausa R2. Agora cada pausa tem a sua thread, gravada na revisão."""
    base = f"{customer['customer_key']}:{conversation_id}"
    return f"{base}:{turn_key}" if turn_key else base


async def run_turn(service, message: str, customer: dict, conversation_id: str | None,
                   *, crash_before_hop: int | None = None, turn_key: str | None = None) -> ChatResponse:
    requested_conversation_id = conversation_id
    resolved_conversation_id = requested_conversation_id or f"conv-{uuid.uuid4().hex[:12]}"
    graph = get_graph(service.store.settings)
    thread_id = checkpoint_thread_id(customer, resolved_conversation_id, turn_key or uuid.uuid4().hex[:12])
    initial: estado.TurnState = {
        "message": message, "customer": estado._no_id(customer),
        "conversation_id": resolved_conversation_id,
        "requested_conversation_id": requested_conversation_id,
        "thread_id": thread_id,
    }
    config = {"configurable": {"thread_id": thread_id, "service": service, "crash_before_hop": crash_before_hop}}
    final_state = await graph.ainvoke(initial, config=config)
    if final_state.get("__interrupt__"):
        return await _paused_output(service, final_state)
    return final_state["output"]


async def _paused_output(service, state: dict) -> ChatResponse:
    """Turno parado no nó `approval`: responde ao cliente que há uma aprovação pendente e grava a conversa.
    O estado inteiro (quadro, caminho, orçamento) fica no checkpoint até a decisão humana."""
    customer, budget, timeline = state["customer"], state["budget"], state["timeline"]
    pending = state["pending_action"]
    from .. import consolidate as consolidate_module
    # A resposta da pausa também é UMA resposta: o que já foi lido (entrega, fatura) + o que aguarda o analista.
    response, event = await consolidate_module.consolidate(
        llm=service.llm, budget=budget, orchestrator_doc=state["registry"].get("orchestrator"),
        message=state["masked"], entries=state["board"], tail=state["tail_notes"])
    timeline.append(event)
    await service._update_conversation(state["conversation_id"], customer, state["masked"], response,
                                       state["current"], state["handoff_chain"], timeline)
    trace_url = await service._persist_trace(state["conversation_id"], customer, state["masked"], response, timeline,
                                             state["current"], service._usage(budget),
                                             (perf_counter() - state["started"]) * 1000, llm_calls=budget.llm_calls)
    await estado.metrics.increment("hitl.paused")
    return service._response(budget, conversation_id=state["conversation_id"], response=response,
                             active_agent=state["current"], route_source=state["route_source"], cache_hit=False,
                             timeline=timeline, usage=service._usage(budget), langfuse_trace_url=trace_url,
                             turn_id=state["turn_id"], agent_path=list(state["handoff_path"]),
                             awaiting_approval={"review_id": pending.get("review_id"), "tool": pending["tool"],
                                                "args": pending["args"], "agent": pending["agent"],
                                                "reason": pending.get("reason")})


async def resume_turn(service, thread_id: str, decision: dict, *, review_id: str | None = None) -> ChatResponse | None:
    """Retoma o turno pausado na thread GRAVADA na revisão. Recusa (None) se a pausa pendente não é
    desta revisão — aprovar R1 nunca executa a escrita de outra pausa."""
    from langgraph.types import Command
    graph = get_graph(service.store.settings)
    config = {"configurable": {"thread_id": thread_id, "service": service}}
    snapshot = await graph.aget_state(config)
    if not snapshot.interrupts:
        return None
    if review_id and (snapshot.interrupts[0].value or {}).get("review_id") != review_id:
        return None
    final_state = await graph.ainvoke(Command(resume=decision), config=config)
    if final_state.get("__interrupt__"):
        return await _paused_output(service, final_state)
    return final_state.get("output")


async def continue_thread(service, thread_id: str) -> ChatResponse | None:
    """Continua do último super-step gravado (`ainvoke(None)`): queda no meio do turno, ou uma escrita
    aprovada que falhou. Nós já concluídos NÃO rodam de novo."""
    graph = get_graph(service.store.settings)
    config = {"configurable": {"thread_id": thread_id, "service": service}}
    snapshot = await graph.aget_state(config)
    if snapshot.interrupts or not snapshot.next:
        return None
    final_state = await graph.ainvoke(None, config=config)
    if final_state.get("__interrupt__"):
        return await _paused_output(service, final_state)
    return final_state.get("output")


async def resume_after_crash(service, thread_id: str) -> ChatResponse | None:
    return await continue_thread(service, thread_id)
