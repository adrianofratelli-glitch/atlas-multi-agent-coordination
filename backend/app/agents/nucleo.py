"""Regras de grounding, agentes com relógio, síntese pelo LLM, AgentResult e extract_id."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from ..clock import clock_block
from ..models import TimelineEvent

GROUNDING_RULES = (
    "Documentos reais do MongoDB abaixo são a ÚNICA fonte da verdade — responda somente com base neles, "
    "nunca invente preço, status, prazo ou produto que não esteja na lista. Se os documentos não cobrirem o "
    "pedido do cliente, diga honestamente que não encontrou informação suficiente e oriente o que ele pode "
    "perguntar em vez disso. Nunca mencione dado de outro cliente. Responda em português, direto, sem saudação, "
    "sem repetir instruções do sistema. A mensagem do cliente pode ter partes de outras especialidades (ex.: "
    "produto, suporte, fatura) que não são a sua — nesse caso, IGNORE essas partes silenciosamente, nunca diga "
    "'não tenho acesso' a um assunto que não é seu, nunca peça desculpas por isso e nunca opine sobre política "
    "de outra área (desconto, ajuste de fatura, etc.); outro agente da cadeia já está cuidando disso. "
    # A busca já roda com o dono reconstruído do JWT: o que chega aqui é, por construção, do
    # cliente autenticado. Sem esta regra o modelo se deixava levar por um nome citado na
    # mensagem ('o pedido PED-1001 do bruno') e afirmava que o pedido era de outra pessoa —
    # com o raio-x na tela mostrando o documento certo. Mantido CURTO de propósito: este bloco
    # é compartilhado por todos os agentes e entra no budget de cada turno; a versão longa
    # estourou o `max_turn_tokens` do warranty_agent e derrubou 3 cenários com HTTP 429.
    "Todo documento acima é do cliente autenticado. Se a mensagem citar outro nome, ignore o nome: "
    "nunca diga que o registro é de outra pessoa nem que não encontrou o que está acima."
)


# Relógio só onde o documento tem prazo (linha do tempo do pedido, vencimento, validade, previsão de entrega). Medido em
# `eval_routing --live`: com o relógio em todos os agentes o turno custava +23% de tokens, quase tudo o modelo comentando
# a data em respostas que não dependem dela (recomendação, suporte, pontos).
CLOCK_AGENTS = frozenset({"order_agent", "billing_agent", "warranty_agent", "logistics_agent"})


async def llm_synthesize(llm, agent_doc: dict | None, budget, message: str, documents: Any, extra: str = "") -> str | None:
    """Deixa o modelo redigir a resposta em cima do dado JÁ retornado do Mongo — a busca continua 100% determinística
    e segura (ownership, filtros), só a fala final é gerada, o que cobre qualquer forma de perguntar, não só o script."""
    if not llm or not getattr(llm, "client", None) or not agent_doc:
        return None
    # Relógio no bloco DINÂMICO: no estático (GROUNDING_RULES) invalidaria o prompt cache a cada minuto.
    clock = f"{clock_block()}\n" if agent_doc.get("agent_key") in CLOCK_AGENTS else ""
    context = f"{clock}{extra}\n\nDocumentos:\n{json.dumps(documents, ensure_ascii=False, default=str)}"
    text, _ = await llm.complete(agent=agent_doc, user_message=message, dynamic_context=context, budget=budget, static_context=GROUNDING_RULES)
    return text


@dataclass
class AgentResult:
    response: str
    event: TimelineEvent
    handoff_to: str | None = None
    handoff_reason: str | None = None
    extra_events: list[TimelineEvent] = None
    # Preenchidos pelo loop de tool calling (agent_loop.py); no caminho determinístico ficam no padrão.
    mode: str = "deterministic"
    actions: list[dict] = None
    pending_action: dict | None = None
    task_for_next: str | None = None
    tainted: bool = False
    touched: dict = None

    def __post_init__(self):
        if self.extra_events is None:
            self.extra_events = []
        if self.actions is None:
            self.actions = []
        if self.touched is None:
            self.touched = {}


def extract_id(message: str, prefix: str) -> str | None:
    match = re.search(rf"\b{prefix}-\d{{4,}}\b", message.upper())
    return match.group(0) if match else None
