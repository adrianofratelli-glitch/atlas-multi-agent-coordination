"""Agente de suporte: base de conhecimento, chamado e o mapa RUNNERS."""

from __future__ import annotations

from time import perf_counter

from ..database import DataStore, run_in_transaction_with_retry, utcnow
from ..models import TimelineEvent
from ..policies import public_document
from ..decisions import build_decision_doc, record_decision
from ..retrieval import KbSearch, search_kb_explained
from ..router import normalize

from . import cobranca_garantia, fidelidade, logistica, nucleo, pedidos, produtos

async def search_kb(store: DataStore, message: str, agent_doc: dict | None = None,
                    category: str | None = None) -> tuple[list[dict], str]:
    """Devolve (artigos, estratégia). A estratégia vira o título do evento de timeline —
    a demo mostra explicitamente se a fusão rodou no servidor ou na aplicação."""
    found = await search_kb_explained(store, message, agent_doc=agent_doc, category=category,
                                      local_rank=produtos._local_rank)
    return found.articles, found.strategy


_KB_TITLES = {
    "rankFusion": "RAG híbrido: $rankFusion server-side",
    "scoreFusion": "RAG híbrido: $scoreFusion server-side (scores normalizados)",
    "rankFusion+rerank": "RAG híbrido: $rankFusion + $rerank server-side",
    "rerank_indisponivel": "RAG híbrido: $rankFusion server-side ($rerank indisponível)",
    "rankFusion_basico": "RAG híbrido: $rankFusion sem sinônimos/fuzzy",
    "vetor": "RAG: só a perna vetorial (lexical indisponível)",
}
_SCORE_FIELDS = ("rrf_score", "score_details", "rerank_score", "fusion_score")


def _kb_events(found: KbSearch, message: str, clean: list[dict], synthesized: bool,
               started: float) -> tuple[TimelineEvent, list[TimelineEvent]]:
    """Evento do RAG com "por que este artigo" (scoreDetails) e o custo do $rerank à parte."""
    why = {item["article_id"]: item for item in found.why()}
    result = [{**doc, "por_que": why.get(doc.get("article_id"), {}).get("explain"),
               "rerank_score": why.get(doc.get("article_id"), {}).get("rerank_score")}
              for doc in clean[:3]]
    title = _KB_TITLES.get(found.strategy, "RAG híbrido com RRF na aplicação") + (" + modelo" if synthesized else "")
    event = TimelineEvent(category="agent", title=title, agent="support_agent", collection="kb_articles",
                          op="hybridSearch",
                          filter={"query": message, "strategy": found.strategy, "config": found.config,
                                  "fallbacks": found.fallbacks, "config_warnings": found.warnings,
                                  "search_ms": found.search_ms},
                          result=result, duration_ms=(perf_counter() - started) * 1000)
    extra: list[TimelineEvent] = []
    status = found.rerank.get("status")
    if found.rerank.get("enabled") and status == "ran":
        extra.append(TimelineEvent(category="agent", title=f"$rerank (Public Preview nos rerank-3*) · {found.rerank['model']}",
                                   agent="support_agent", collection="kb_articles", op="hybridSearch",
                                   filter={"model": found.rerank["model"], "pool": found.rerank["pool"],
                                           "preview": found.rerank["preview"]},
                                   result={"reordenou": [d.get("article_id") for d in clean[:KB_LIMIT_FOR_EVENT]]},
                                   duration_ms=found.rerank_ms or 0))
    elif found.rerank.get("enabled"):
        extra.append(TimelineEvent(category="agent", title="$rerank indisponível — ordem da fusão mantida",
                                   agent="support_agent", collection="kb_articles", op="hybridSearch",
                                   filter={"model": found.rerank["model"]}, result={"fallbacks": found.fallbacks}))
    return event, extra


KB_LIMIT_FOR_EVENT = 4


async def open_support_ticket(store: DataStore, customer: dict, subject: str, conversation_id: str,
                              started: float):
    """Um chamado humano por conversa (id derivado da conversa = `_id`: idempotente sob duplo clique).
    Devolve (existing_or_None, ticket)."""
    import hashlib
    suffix = (hashlib.sha256(f"{customer['customer_key']}:{conversation_id}".encode()).hexdigest()[:8].upper()
              if conversation_id else str(int(started * 1000) % 100000))
    ticket_id = f"TCK-{customer['customer_key'].upper()}-{suffix}"
    ticket = {"_id": ticket_id, "ticket_id": ticket_id, "customer_key": customer["customer_key"], "area": customer["area"],
              "conversation_id": conversation_id, "subject": subject[:200], "status": "aberto", "created_at": utcnow()}

    async def _write(tx):
        existing = await store.find_one("support_tickets", {"ticket_id": ticket_id, "customer_key": customer["customer_key"]}, session=tx)
        if existing:
            return existing
        await store.insert_one("support_tickets", ticket, session=tx)
        await record_decision(store, build_decision_doc(
            action="support_ticket_open", subject_id=ticket["ticket_id"],
            customer_key=customer["customer_key"], agent="support_agent",
            conversation_id=conversation_id,
            reasoning="Cliente pediu explicitamente atendimento humano.",
            payload={"subject": ticket["subject"], "area": ticket["area"]},
        ), severity="warning", session=tx)
        return None
    try:
        existing = await run_in_transaction_with_retry(store, _write, max_attempts=6)
    except Exception as exc:  # noqa: BLE001 — só a colisão de _id vira "já aberto"; o resto sobe
        if getattr(exc, "code", None) != 11000:
            raise
        existing = await store.find_one("support_tickets", {"ticket_id": ticket_id, "customer_key": customer["customer_key"]})
        if not existing:
            raise
    return existing, ticket


async def run_support_agent(store: DataStore, message: str, customer: dict, llm=None, budget=None, agent_doc=None, scope_hint: str = "", context: dict | None = None) -> nucleo.AgentResult:
    started = perf_counter()
    found = await search_kb_explained(store, message, agent_doc=agent_doc, local_rank=produtos._local_rank)
    clean = [{k: v for k, v in public_document(item).items() if k not in _SCORE_FIELDS}
             for item in found.articles]
    evidence = clean[0] if clean else None
    response = (
        f"A orientação da base é: {evidence['content']}" if evidence else
        "Não achei um artigo da base que cubra exatamente esse caso. Me descreva o que acontece "
        "(o que você fez, o que aconteceu, e desde quando) que eu diagnostico — ou peça um atendente "
        "que eu abro um chamado agora."
    )
    wants_recommendation = any(term in normalize(message) for term in ("parecido", "parecida", "similar", "mais barato", "mais barata", "recomenda"))
    handoff_note = (
        "O cliente também pediu uma recomendação de produto — você é o agente de SUPORTE, não tem o catálogo. "
        "NÃO diga que não tem acesso a preços/catálogo: diga em uma frase curta que vai conectar com o "
        "especialista em produtos, que ele já vai trazer as opções a seguir. Não repita o pedido de saber qual "
        "modelo foi comprado se o cliente já descreveu o produto na mensagem."
        if wants_recommendation else
        "Se nenhum artigo cobrir o problema relatado, diga que vai escalar/orientar de forma genérica em vez de inventar um passo a passo."
    )
    synthesized = await nucleo.llm_synthesize(llm, agent_doc, budget, message, clean, handoff_note)
    event, extra_events = _kb_events(found, message, clean, bool(synthesized), started)
    final_response = synthesized or response

    wants_escalation = any(term in normalize(message) for term in ("abrir chamado", "falar com humano", "escalar", "atendente", "chamado"))
    if wants_escalation:
        # KB sem evidência confiável (ou pedido explícito de escalonar): abre chamado real em vez de deixar
        # o cliente sem próximo passo — mais uma ação de escrita além do write único do order_agent.
        # Um chamado humano aberto por conversa. O id era derivado do relógio, então duplo clique,
        # retry de rede ou F5 abriam um chamado por requisição (medido no Atlas: 3 cliques, 3
        # chamados). Agora o id é derivado da conversa e o `_id` do documento É esse id: duas
        # transações concorrentes colidem no mesmo `_id` (WriteConflict → retry), e quem repete
        # encontra o chamado já aberto e o devolve em vez de criar outro.
        existing, ticket = await open_support_ticket(store, customer, message, (context or {}).get("conversation_id", ""), started)
        ticket_id = ticket["ticket_id"]
        if existing:
            final_response += f"\n\nO chamado **{ticket_id}** já está aberto para esta conversa — nosso time entra em contato em até 24h."
            extra_events.append(TimelineEvent(category="agent", title="Chamado de suporte já aberto (idempotência)", agent="support_agent", collection="support_tickets", op="read", result=public_document(existing)))
            if wants_recommendation:
                return nucleo.AgentResult(final_response, event, "product_agent", "cliente pediu alternativa de produto após o diagnóstico", extra_events=extra_events)
            return nucleo.AgentResult(final_response, event, extra_events=extra_events)
        final_response += f"\n\nAbri o chamado **{ticket['ticket_id']}** para acompanhamento humano — nosso time entra em contato em até 24h."
        extra_events.append(TimelineEvent(category="agent", title="Chamado de suporte aberto", agent="support_agent", collection="support_tickets", op="write", result=public_document(ticket)))

    if wants_recommendation:
        return nucleo.AgentResult(final_response, event, "product_agent", "cliente pediu alternativa de produto após o diagnóstico", extra_events=extra_events)
    return nucleo.AgentResult(final_response, event, extra_events=extra_events)


RUNNERS = {
    "order_agent": pedidos.run_order_agent,
    "product_agent": produtos.run_product_agent,
    "support_agent": run_support_agent,
    "billing_agent": cobranca_garantia.run_billing_agent,
    "warranty_agent": cobranca_garantia.run_warranty_agent,
    "loyalty_agent": fidelidade.run_loyalty_agent,
    "logistics_agent": logistica.run_logistics_agent,
}
