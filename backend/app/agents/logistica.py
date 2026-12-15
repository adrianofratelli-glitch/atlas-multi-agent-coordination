"""Agente de logística: remessa, reagendamento e notícias da transportadora."""

from __future__ import annotations

from time import perf_counter

from ..clock import days_from_today
from ..database import DataStore, run_in_transaction_with_retry
from ..guidance import customer_snapshot, no_data_reply
from ..models import TimelineEvent
from ..policies import public_document, safe_shipment_filter
from ..decisions import build_decision_doc, record_decision
from ..router import normalize
from .. import web_search

from . import nucleo, pedidos

async def load_shipment(store: DataStore, customer: dict, order_id: str | None, explicit: bool):
    """Entrega do titular; com a conta de prazo feita em Python (nunca pelo modelo)."""
    shipment, query = None, {"owner_customer_key": customer["customer_key"]}
    if order_id:
        query = safe_shipment_filter({"order_id": order_id}, customer["customer_key"])
        shipment = await store.find_one("shipments", query)
    if not shipment and not explicit:
        query = {"owner_customer_key": customer["customer_key"]}
        shipments = await store.find_many("shipments", query, limit=1, sort=[("estimated_delivery", -1)])
        shipment = shipments[0] if shipments else None
    clean = public_document(shipment)
    if clean and clean.get("current_location") != "Entregue":
        # Conta feita aqui, não pelo modelo: sem a data de hoje, uma previsão vencida era lida como futura.
        days = days_from_today(clean.get("estimated_delivery"))
        if days is not None:
            clean = {**clean, "days_until_delivery": days, "delivery_overdue": days < 0}
    return clean, query


async def request_reschedule(store: DataStore, customer: dict, clean: dict, query: dict,
                             conversation_id: str, started: float):
    """Escrita restrita: só a sinalização `reschedule_requested` (quem confirma a data é a transportadora)."""
    async def _write(tx):
        await store.update_one("shipments", query, {"$set": {"reschedule_requested": True}}, session=tx)
        await record_decision(store, build_decision_doc(
            action="shipment_reschedule", subject_id=clean.get("order_id", ""),
            customer_key=customer["customer_key"], agent="logistics_agent",
            conversation_id=conversation_id,
            reasoning="Cliente pediu reagendamento da entrega.",
            payload={"carrier": clean.get("carrier"), "tracking_code": clean.get("tracking_code")},
        ), session=tx)
    await run_in_transaction_with_retry(store, _write)
    response = f"Reagendamento solicitado para o pedido {clean['order_id']}. A transportadora **{clean['carrier']}** vai confirmar uma nova janela de entrega em até 24h."
    event = TimelineEvent(category="agent", title="Reagendamento de entrega solicitado", agent="logistics_agent", collection="shipments", op="write", filter=query, result={**clean, "reschedule_requested": True}, duration_ms=(perf_counter() - started) * 1000)
    return response, event


async def carrier_news(store: DataStore, customer: dict, clean: dict, web_cfg: dict | None):
    """Busca web (ADR-005): só com previsão vencida + ferramenta ligada; consulta montada do documento."""
    if not (clean.get("delivery_overdue") and web_cfg and clean.get("carrier")):
        return "", []
    web_text, web_event = await web_search.search(
        store, web_search.carrier_query(clean["carrier"]), area=customer["area"],
        customer_key=customer["customer_key"], agent="logistics_agent", cfg=web_cfg)
    return web_text, [web_event]


async def run_logistics_agent(store: DataStore, message: str, customer: dict, llm=None, budget=None, agent_doc=None, scope_hint: str = "", context: dict | None = None) -> nucleo.AgentResult:
    started = perf_counter()
    explicit_order_id = nucleo.extract_id(message, "PED")
    order_id = explicit_order_id or (context or {}).get("active_order_id")
    clean, query = await load_shipment(store, customer, order_id, bool(explicit_order_id))
    if not clean:
        snapshot = await customer_snapshot(store, customer)
        response = no_data_reply("shipment", snapshot, identifier=explicit_order_id)
        event = TimelineEvent(category="agent", title="Consulta de logística", agent="logistics_agent", collection="shipments", op="read", filter=query, result=[], duration_ms=(perf_counter() - started) * 1000)
        return nucleo.AgentResult(response, event)

    normalized = normalize(message)
    wants_final_order_confirmation = any(
        term in normalized
        for term in (
            "volte para confirmar",
            "confirme que a troca",
            "confirmar que a troca",
            "confirme que o reembolso",
            "confirmar que o reembolso",
            "status final",
        )
    )
    order_already_ran = "order_agent" in (context or {}).get("handoff_path", [])
    from ..tools import RESCHEDULE_TERMS, _wants
    wants_reschedule = _wants(message, RESCHEDULE_TERMS)
    if wants_reschedule and clean["current_location"] != "Entregue":
        # escrita restrita: só um campo de sinalização, nunca a transportadora/prazo real — quem confirma
        # a nova data é a transportadora, o sistema só registra o pedido de reagendamento.
        response, event = await request_reschedule(store, customer, clean, query,
                                                   (context or {}).get("conversation_id", ""), started)
        if wants_final_order_confirmation and order_already_ran:
            return nucleo.AgentResult(response, event, "order_agent", "cliente pediu confirmação final do pedido após a etapa logística")
        return nucleo.AgentResult(response, event)

    response = f"Pedido {clean['order_id']}: transportadora **{clean['carrier']}**, código **{clean['tracking_code']}**, {clean['current_location']}, previsão **{clean['estimated_delivery']}**."
    if clean.get("delivery_overdue"):
        response += (f" A previsão venceu há {-clean['days_until_delivery']} dia(s); se quiser, peço o reagendamento "
                     "à transportadora.")
    # Busca web (ADR-005): decidida pelo SERVIDOR (previsão vencida, fato calculado acima + ferramenta ligada para a
    # área no tool_registry) e com consulta montada do documento — o texto do cliente não sai do processo.
    web_text, web_events = await carrier_news(store, customer, clean, (context or {}).get("web_cfg"))
    if web_events:
        sources = (web_events[0].result or {}).get("sources") or []
        if sources:
            response += f" Notícias recentes sobre a {clean['carrier']}: {sources[0]}"
    trivial = pedidos._is_trivial_lookup(message, order_id) and not web_text
    instruction = ("O cliente pode perguntar qualquer coisa sobre transportadora, rastreio, localização ou previsão de entrega — "
                   "responda com base no documento acima, nunca invente transportadora ou prazo. Se `delivery_overdue` for "
                   "true, diga que a previsão já passou (há `-days_until_delivery` dias) e ofereça o reagendamento.")
    if web_text:
        instruction += f"\n\n{web_search.WEB_GROUNDING}\n{web_text}"
    synthesized = None if trivial else await nucleo.llm_synthesize(llm, agent_doc, budget, message, clean, instruction + scope_hint)
    if synthesized and web_events and "http" not in synthesized:
        # Citar a fonte é regra de servidor, não pedido ao modelo: medido ao vivo, ele às vezes resume as fontes
        # ("são antigas, não confirmam a situação") sem dar o link de nenhuma.
        sources = (web_events[0].result or {}).get("sources") or []
        if sources:
            synthesized += "\n\nFontes consultadas: " + " · ".join(sources[:2])
    title = "Consulta de logística" + (" (resposta sintetizada pelo modelo)" if synthesized else " (modo econômico, sem chamada ao modelo)" if trivial else "")
    event = TimelineEvent(category="agent", title=title, agent="logistics_agent", collection="shipments", op="read", filter=query, result=clean, duration_ms=(perf_counter() - started) * 1000)
    if wants_final_order_confirmation and order_already_ran:
        return nucleo.AgentResult(synthesized or response, event, "order_agent", "cliente pediu confirmação final do pedido após a etapa logística", extra_events=web_events)
    return nucleo.AgentResult(synthesized or response, event, extra_events=web_events)
