"""Métricas, TurnState (contrato do estado do turno) e utilidades sem I/O."""

from __future__ import annotations

from typing import Optional, TypedDict

from .. import metrics as metrics_module
from ..budget import TurnBudget
from ..router import RouteDecision

metrics = metrics_module.metrics


class TurnState(TypedDict, total=False):
    message: str
    customer: dict
    conversation_id: str
    requested_conversation_id: Optional[str]
    masked: str
    timeline: list
    registry: dict
    budget: TurnBudget
    conversation: Optional[dict]
    quick_decision: Optional[RouteDecision]
    scope_verdict: Optional[dict]
    no_domain_signal: bool
    suspicious: bool
    pre_route: Optional[str]
    canned_route: bool
    weak_product_route: bool
    written_facts: list
    fanout_targets: Optional[list]
    decision: RouteDecision
    scope_reason: Optional[str]
    chat_verdict: bool
    target: str
    route_source: str
    cascade: object
    output: object
    started: float
    # Chaves "privadas" repassadas entre nós — precisam estar declaradas aqui:
    # uma chave que um nó retorna e que não é campo do TypedDict é DESCARTADA
    # em silêncio pelo StateGraph, não vira erro na hora do `return` (já
    # derrubou dois cenários na PoV irmã singleagent antes de virar regra
    # fixa aqui — ver backend/agent_graph.py daquela PoV).
    _guardrail_blocked: bool
    _own_pii: bool
    # Config efetiva da busca web para a área do cliente (tool_registry), ou None = desligada (ADR-005).
    web_cfg: Optional[dict]
    # Cadeia de agentes, um hop por super-step (ADR-011/012).
    tail_start: int
    first_hint: str
    current: str
    hop: int
    visit_counts: dict
    handoff_path: list
    responses: list
    tail_notes: list
    board: list
    handoff_chain: list
    web_tainted: bool
    loop_visits: list
    next_agent: Optional[str]
    next_task: Optional[str]
    next_task_in: Optional[str]
    pending_action: Optional[dict]
    turn_id: str
    thread_id: str
    approval_decision: Optional[dict]
    detected: dict
    hitl_policies: list
    touched: dict
    plan: list
    parallel_with: list
    next_companions: list
    resumed: bool
    final_response: str


def _svc(config):
    return config["configurable"]["service"]


def _no_id(doc):
    """Remove `_id` (bson.ObjectId) de um documento do Mongo antes dele entrar no
    estado do grafo. O checkpointer serializa o estado inteiro a cada super-step, e
    ObjectId não é serializável — um documento cru vindo de `find_one`/`find_many`
    quebrava o `MongoDBSaver.put()` bem no fim do turno: o nó já tinha terminado e
    gravado no banco de verdade, mas a exceção do checkpoint subia por cima disso,
    o handler global caía no caminho degradado e devolvia um `conversation_id` novo
    e diferente do que a conversa REAL usou — a resposta ao cliente e o documento
    gravado divergiam (visto primeiro pelo cenário de caos `crash_resume`)."""
    if doc is None:
        return None
    return {key: value for key, value in doc.items() if key != "_id"}
