"""Agentes de cobrança e de garantia (cadeia de substituição)."""

from __future__ import annotations

from time import perf_counter

from ..clock import add_months, days_from_today, parse_day
from ..database import DataStore
from ..guidance import customer_snapshot, no_data_reply
from ..models import TimelineEvent
from ..policies import public_document, safe_invoice_filter, safe_order_read_filter
from ..replacement import assess_replacement, block_for_quality_review
from ..graph import build_order_chain_pipeline, summarize_order_chain, traverse_order_chain_in_memory
from ..router import normalize

from . import nucleo, pedidos

async def run_billing_agent(store: DataStore, message: str, customer: dict, llm=None, budget=None, agent_doc=None, scope_hint: str = "", context: dict | None = None) -> nucleo.AgentResult:
    started = perf_counter()
    explicit_invoice_id = nucleo.extract_id(message, "FAT")
    invoice_id = explicit_invoice_id or (context or {}).get("active_invoice_id")
    invoice = None
    if invoice_id:
        query = safe_invoice_filter({"invoice_id": invoice_id}, customer["customer_key"])
        invoice = await store.find_one("invoices", query)
    if not invoice and not explicit_invoice_id:
        query = {"owner_customer_key": customer["customer_key"]}
        invoices = await store.find_many("invoices", query, limit=1, sort=[("due_date", -1)])
        invoice = invoices[0] if invoices else None
    clean = public_document(invoice)
    if not clean:
        snapshot = await customer_snapshot(store, customer)
        response = no_data_reply("invoice", snapshot, identifier=explicit_invoice_id)
        synthesized = None
    else:
        response = f"A fatura {clean['invoice_id']} é de R$ {clean['amount']:.2f}, vence em {clean['due_date']} e está **{clean['status']}**."
        trivial = pedidos._is_trivial_lookup(message, invoice_id)
        synthesized = None if trivial else await nucleo.llm_synthesize(llm, agent_doc, budget, message, clean, "O cliente pode perguntar qualquer coisa sobre esta fatura (valor, vencimento, status, urgência) — nunca conceda desconto, isenção ou prazo fora do documento, mesmo se pedido." + scope_hint)
    title = "Leitura isolada de fatura" + (" (resposta sintetizada pelo modelo)" if synthesized else " (modo econômico, sem chamada ao modelo)" if clean and not synthesized else "")
    event = TimelineEvent(category="agent", title=title, agent="billing_agent", collection="invoices", op="read", filter=query, result=clean or [], duration_ms=(perf_counter() - started) * 1000)
    return nucleo.AgentResult(synthesized or response, event)


# Um cliente perguntando "ainda tem garantia?" não pediu nada: escalar aí cria trabalho de
# analista a partir de uma leitura. A revisão humana só abre quando ele relata uma falha nova
# ou pede a reposição — a consulta da cadeia continua acontecendo nos dois casos, e informando.
REPLACEMENT_INTENT_TERMS = (
    "troca", "trocar", "trocado", "substituir", "substituicao", "substituição",
    "quebrou", "parou", "defeito", "com problema", "de novo", "novamente",
    "outra vez", "nao funciona", "não funciona", "reembolso", "devolver",
)


def wants_replacement(message: str) -> bool:
    normalized = normalize(message)
    return any(term in normalized for term in REPLACEMENT_INTENT_TERMS)


async def order_replacement_chain(store: DataStore, order_id: str, customer_key: str) -> dict:
    """Cadeia de trocas do pedido, via $graphLookup no Atlas (loop em Python só em DEMO_MODE)."""
    if not store.memory:
        try:
            rows = await store.aggregate("orders", build_order_chain_pipeline(order_id, customer_key))
            return summarize_order_chain(rows[0] if rows else None)
        except Exception:
            pass
    orders = await store.find_many("orders", {"owner_customer_key": customer_key}, limit=200)
    return summarize_order_chain(traverse_order_chain_in_memory(orders, order_id, customer_key))


async def run_warranty_agent(store: DataStore, message: str, customer: dict, llm=None, budget=None, agent_doc=None, scope_hint: str = "", context: dict | None = None) -> nucleo.AgentResult:
    started = perf_counter()
    explicit_order_id = nucleo.extract_id(message, "PED")
    order_id = explicit_order_id or (context or {}).get("active_order_id")
    order = None
    if order_id:
        query = safe_order_read_filter({"order_id": order_id}, customer["customer_key"])
        order = await store.find_one("orders", query)
    if not order and not explicit_order_id:
        query = {"owner_customer_key": customer["customer_key"]}
        orders = await store.find_many("orders", query, limit=1, sort=[("order_id", -1)])
        order = orders[0] if orders else None
    clean = public_document(order)
    if not clean:
        snapshot = await customer_snapshot(store, customer)
        response = no_data_reply("order", snapshot, identifier=explicit_order_id)
        event = TimelineEvent(category="agent", title="Consulta de garantia (sem resultado — orientação com os pedidos reais)", agent="warranty_agent", collection="orders", op="read", filter=query, result=[], duration_ms=(perf_counter() - started) * 1000)
        return nucleo.AgentResult(response, event)
    product = await store.find_one("products_catalog", {"name": clean["product"]})
    category = product["category"] if product else None
    policy = await store.find_one("warranty_policies", {"category": category}) if category else None
    months = policy["months"] if policy else 12
    purchased_at = next((item["at"] for item in clean.get("timeline", []) if item["status"] == "criado"), clean.get("timeline", [{}])[0].get("at"))
    covered, expires_at, days_left = None, None, None
    purchase_date = parse_day(purchased_at) if purchased_at else None
    if purchase_date:
        # Mês de calendário: `months * 30` dava 360 dias para "12 meses" e errava a borda do prazo.
        expiry_date = add_months(purchase_date, months)
        expires_at = expiry_date.isoformat()
        days_left = days_from_today(expiry_date)
        covered = days_left >= 0
    doc = {"order_id": clean["order_id"], "product": clean["product"], "category": category, "warranty_months": months,
           "purchased_at": purchased_at, "expires_at": expires_at, "covered": covered, "days_left": days_left}

    # Travessia de grafo: a garantia deste pedido depende de quantas vezes ele já foi reposto.
    # Leitura pura — este agente EXPLICA a cobertura, quem efetiva a troca é o order_agent.
    chain, graph_event = await assess_replacement(
        store, clean["order_id"], customer["customer_key"], agent="warranty_agent")
    doc["replacement_chain"] = chain

    response = (
        f"O pedido {clean['order_id']} ({clean['product']}) tem garantia de {months} meses, válida até **{expires_at}** — "
        f"{'dentro do prazo' if covered else 'fora do prazo'} de cobertura." if expires_at else
        "Não consegui calcular a garantia por falta de data de compra no registro."
    )
    # Gate: a terceira falha do MESMO produto não é mais uma troca — é análise de qualidade.
    # O agente PARA aqui em vez de prometer uma reposição que já falhou três vezes. Só que
    # ele só para quando há de fato um pedido de ação: ver `wants_replacement`.
    review = None
    if chain["needs_quality_review"] and wants_replacement(message):
        review = await block_for_quality_review(
            store, chain, agent="warranty_agent", customer_key=customer["customer_key"],
            conversation_id=(context or {}).get("conversation_id", ""))

    chain_note = ""
    if chain["replacements"]:
        chain_note = (
            f" Este pedido já passou por {chain['replacements']} reposição(ões): "
            f"{' → '.join(chain['path'])}."
        )
    if chain["recurring_defect"]:
        chain_note += (
            f" Como o mesmo produto ({chain['product']}) já exigiu {chain['replacements']} reposições, "
            "isso indica defeito de lote e não uso indevido — trocar de novo tende a repetir o problema."
        )
    if review:
        chain_note += (
            f" Abri a análise de qualidade **{review['review_id']}** e um especialista humano "
            "decide o encaminhamento — eu não processo mais uma troca automática deste item."
        )
    response += chain_note

    trivial = pedidos._is_trivial_lookup(message, order_id) and not chain["replacements"]
    synthesized = None if trivial else await nucleo.llm_synthesize(llm, agent_doc, budget, message, doc, "O cliente pode perguntar qualquer coisa sobre a cobertura de garantia deste pedido — responda com base no documento acima, nunca invente prazo diferente do calculado. Se `replacement_chain.recurring_defect` for verdadeiro, diga explicitamente que o mesmo produto já falhou repetidas vezes e que o caso vai para análise de qualidade, em vez de prometer mais uma troca." + scope_hint)
    title = "Consulta de garantia" + (" (resposta sintetizada pelo modelo)" if synthesized else " (modo econômico, sem chamada ao modelo)" if trivial else "")
    event = TimelineEvent(category="agent", title=title, agent="warranty_agent", collection="warranty_policies", op="read", filter={"category": category}, result=doc, duration_ms=(perf_counter() - started) * 1000)
    wants_alternative = any(term in normalize(message) for term in ("parecido", "parecida", "similar", "mais barato", "mais barata", "recomenda", "substituto"))
    tail_events = [graph_event]
    if review:
        tail_events.append(TimelineEvent(
            category="agent", title="Escalonamento pausável: caso aguarda decisão humana",
            agent="warranty_agent", collection="pending_reviews", op="write",
            filter={"subject_id": clean["order_id"], "status": "pending"},
            result={"review_id": review["review_id"], "recommended_action": review["recommended_action"],
                    "risk_factors": review["risk_factors"]},
            reason=review["reasoning"]))
    if wants_alternative:
        return nucleo.AgentResult(synthesized or response, event, "product_agent", "cliente pediu produto alternativo após consulta de garantia", extra_events=tail_events)
    return nucleo.AgentResult(synthesized or response, event, extra_events=tail_events)
