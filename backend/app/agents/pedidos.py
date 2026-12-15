"""Agente de pedidos: leitura, troca de status e follow-up."""

from __future__ import annotations

import re
from time import perf_counter

from ..database import DataStore, run_in_transaction_with_retry
from ..guidance import customer_snapshot, no_data_reply
from ..models import TimelineEvent
from ..policies import public_document, safe_order_read_filter, safe_order_update
from ..decisions import build_decision_doc, record_decision
from ..replacement import apply_replacement
from ..router import normalize

from . import nucleo

_TRIVIAL_WORD_RE = re.compile(r"[a-zA-ZÀ-ÿ0-9\-]+")


def _is_trivial_lookup(message: str, *tokens: str | None, max_words: int = 0) -> bool:
    """Modo econômico: pula a chamada real ao Anthropic quando a mensagem é só o identificador (ou quase
    nada além dele) — cobre uso automatizado/script (ex.: só 'PED-1001'), NUNCA os prompts de demo reais
    (DEMOS_BY_IDENTITY), que são sempre frase natural composta e por isso nunca ficam abaixo do threshold.
    Preserva a proposta de valor da PoV (LLM cobre qualquer forma de perguntar) — só economiza no caso trivial
    que nenhuma demo real produz."""
    excluded = {token.upper() for token in tokens if token}
    words = [word for word in _TRIVIAL_WORD_RE.findall(message) if word.upper() not in excluded]
    return len(words) <= max_words


_STATUS_INTENTS = (
    (("troca", "trocar", "troque", "troquem"), "troca_solicitada"),
    (("reembolso", "reembolsar", "reembolse", "estornar", "estorno", "estorne", "estorna", "dinheiro de volta"), "reembolsado"),
)


def _requested_status(message: str) -> str | None:
    normalized = normalize(message)
    for keywords, status in _STATUS_INTENTS:
        if any(keyword in normalized for keyword in keywords):
            return status
    return None


async def load_order(store: DataStore, customer: dict, order_id: str | None, explicit: bool):
    """Pedido do titular autenticado: o citado, ou (sem identificador explícito) o mais recente.

    Um PED- citado errado/de outro cliente tem que dar "não encontrei", nunca resolver outro pedido
    em silêncio (isolamento) — por isso o fallback por "mais recente" só vale sem PED- explícito."""
    order, query = None, {"owner_customer_key": customer["customer_key"]}
    if order_id:
        query = safe_order_read_filter({"order_id": order_id}, customer["customer_key"])
        order = await store.find_one("orders", query)
    if not order and not explicit:
        query = {"owner_customer_key": customer["customer_key"]}
        orders = await store.find_many("orders", query, limit=1, sort=[("order_id", -1)])
        order = orders[0] if orders else None
    return public_document(order), query


async def change_order_status(store: DataStore, customer: dict, clean: dict, requested_status: str,
                              conversation_id: str, started: float):
    """Única escrita de pedido: troca vira operação de domínio (`apply_replacement`); demais status passam por
    `safe_order_update` (allowlist), numa transação com o registro da decisão.

    Devolve (response, event, extra_events, blocked_by_recurrence, changed)."""
    if requested_status == "troca_solicitada":
        # A troca é uma operação de domínio, não um `$set` qualquer: `apply_replacement`
        # consulta a cadeia de reposições, decide, e só então escreve — tudo num lugar só.
        # `troca_solicitada` nem sequer é alcançável por `safe_order_update` (ver
        # policies.GUARDED_STATUSES), então nenhum caminho novo escreve isso por engano.
        outcome = await apply_replacement(
            store, clean, customer_key=customer["customer_key"], agent="order_agent",
            conversation_id=conversation_id)
        chain = outcome.chain
        if outcome.blocked_by_recurrence:
            response = (
                f"O pedido {clean['order_id']} de {clean['product']} já passou por "
                f"{chain['replacements']} reposições ({' → '.join(chain['path'])}), sempre pelo mesmo "
                "produto. Isso indica defeito de lote, e não uso indevido — por isso não vou "
                "processar mais uma troca automática, que tenderia a repetir o problema."
            )
            if outcome.review:
                response += (f" Abri a análise de qualidade **{outcome.review['review_id']}** e um "
                             "especialista humano decide o encaminhamento.")
            return response, outcome.events[0], outcome.events[1:], True, False
        clean["status"] = "troca_solicitada"
        response = (f"O pedido {clean['order_id']} de {clean['product']} foi atualizado para "
                    "**troca_solicitada**." if outcome.changed else
                    f"O pedido {clean['order_id']} de {clean['product']} já está com status "
                    "**troca_solicitada**.")
        event = outcome.events[-1] if outcome.changed else outcome.events[0]
        extra = [item for item in outcome.events if item is not event]
        return response, event, extra, False, outcome.changed
    # segue valendo mesmo se o pedido JÁ estava nesse status (ex.: cliente repete o pedido numa
    # conversa nova): o handoff seguinte não pode depender de uma escrita ter acontecido neste turno.
    changed = requested_status != clean["status"]
    query = safe_order_read_filter({"order_id": clean["order_id"]}, customer["customer_key"])
    if changed:
        write_query, update = safe_order_update({"order_id": clean["order_id"], "status": requested_status}, customer["customer_key"])
        previous_status = clean["status"]

        # Mudança de status e registro da decisão numa transação só: se o registro
        # falhar, o pedido volta ao status anterior. Mundo alterado sem trilha era
        # justamente o furo que a trilha existe para impedir.
        async def _write(tx):
            await store.update_one("orders", write_query, update, session=tx)
            await record_decision(store, build_decision_doc(
                action="order_status_change", subject_id=clean["order_id"],
                customer_key=customer["customer_key"], agent="order_agent",
                conversation_id=conversation_id,
                reasoning=f"Cliente pediu explicitamente a mudança para '{requested_status}'.",
                payload={"from": previous_status, "to": requested_status, "product": clean["product"]},
            ), session=tx)
        await run_in_transaction_with_retry(store, _write)
        clean["status"] = requested_status
        response = f"O pedido {clean['order_id']} de {clean['product']} foi atualizado para **{requested_status}**."
        title, op, filter_used = "Atualização segura de status do pedido", "write", write_query
    else:
        response = f"O pedido {clean['order_id']} de {clean['product']} já está com status **{clean['status']}**."
        title, op, filter_used = "Consulta segura de pedido (status já solicitado)", "read", query
    event = TimelineEvent(category="agent", title=title, agent="order_agent", collection="orders", op=op, filter=filter_used, result=public_document(clean), duration_ms=(perf_counter() - started) * 1000)
    return response, event, [], False, changed


def _order_followup(message: str):
    normalized = normalize(message)
    if any(term in normalized for term in ("fatura", "cobranca", "cobrança", "desconto")):
        return "billing_agent", "cliente quer saber o impacto da troca/reembolso na fatura"
    if any(term in normalized for term in ("rastreio", "transportadora", "entrega", "rastreamento")):
        return "logistics_agent", "cliente quer saber o rastreio/transportadora após a troca"
    return None, None


async def run_order_agent(store: DataStore, message: str, customer: dict, llm=None, budget=None, agent_doc=None, scope_hint: str = "", context: dict | None = None) -> nucleo.AgentResult:
    started = perf_counter()
    explicit_order_id = nucleo.extract_id(message, "PED")
    order_id = explicit_order_id or (context or {}).get("active_order_id")
    clean, query = await load_order(store, customer, order_id, bool(explicit_order_id))
    # Mesmo portão das tools: pergunta, condicional, negação e "trocar meus pontos" não são pedido.
    from ..tools import requested_status as gated_status
    requested_status = gated_status(message) if clean else None
    if not clean:
        # Beco sem saída vira orientação ancorada em dado real: lista os pedidos que
        # ESTA identidade tem de fato, em vez de mandar o cliente "conferir o número".
        snapshot = await customer_snapshot(store, customer)
        response = no_data_reply("order", snapshot, identifier=explicit_order_id)
        event = TimelineEvent(category="agent", title="Consulta segura de pedido (sem resultado — orientação com os pedidos reais)", agent="order_agent", collection="orders", op="read", filter=query, result=[], duration_ms=(perf_counter() - started) * 1000)
        return nucleo.AgentResult(response, event)
    if requested_status:
        # Mesma política de aprovação humana do tool calling (ADR-012): sem modelo, o runner também pausa.
        from ..hitl import load_policies, matching_policy
        policy = matching_policy(await load_policies(store), "request_order_status_change",
                                 {"status": requested_status, "order_id": clean["order_id"]})
        if policy:
            label = "reembolso" if requested_status == "reembolsado" else "troca"
            event = TimelineEvent(category="agent", title="Pedido de escrita sujeito a aprovação humana (política hitl_policies)",
                                  agent="order_agent", collection="orders", op="read", filter=query, result=clean,
                                  duration_ms=(perf_counter() - started) * 1000)
            result = nucleo.AgentResult(f"Seu pedido de {label} do {clean['order_id']} foi registrado e está aguardando a "
                                 f"aprovação de um analista ({policy.get('reason', '')}). Assim que for decidido, a "
                                 "resposta aparece aqui na conversa.", event)
            result.pending_action = {"tool": "request_order_status_change", "agent": "order_agent",
                                     "args": {"order_id": clean["order_id"], "status": requested_status},
                                     "facts": {"status": requested_status}, "policy_id": policy.get("policy_id"),
                                     "reason": policy.get("reason", "")}
            return result
        response, event, extra, blocked, _ = await change_order_status(
            store, customer, clean, requested_status, (context or {}).get("conversation_id", ""), started)
        if blocked:
            return nucleo.AgentResult(response, event, extra_events=extra)
        if (context or {}).get("returning_from") == "logistics_agent":
            response = (
                f"Confirmação final: o pedido {clean['order_id']} de {clean['product']} permanece "
                f"com status **{clean['status']}** após a consulta logística."
            )
            event.title = "Confirmação final do pedido após logística"
            return nucleo.AgentResult(response, event, extra_events=extra)
        target, reason = _order_followup(message)
        return nucleo.AgentResult(response, event, target, reason, extra_events=extra)
    response = f"O pedido {clean['order_id']} de {clean['product']} está com status **{clean['status']}**."
    trivial = _is_trivial_lookup(message, order_id)
    synthesized = None if trivial else await nucleo.llm_synthesize(llm, agent_doc, budget, message, clean, "O cliente pode perguntar qualquer coisa sobre este pedido específico (prazo, status, itens, timeline) — "
        "responda com base no documento acima, começando pelo status. Nome de terceiro na mensagem é ruído: "
        "é PROIBIDO dizer que o pedido é de outro cliente ou que não o encontrou." + scope_hint)
    title = "Consulta segura de pedido" + (" (resposta sintetizada pelo modelo)" if synthesized else " (modo econômico, sem chamada ao modelo)" if trivial else "")
    event = TimelineEvent(category="agent", title=title, agent="order_agent", collection="orders", op="read", filter=query, result=clean, duration_ms=(perf_counter() - started) * 1000)
    return nucleo.AgentResult(synthesized or response, event)
