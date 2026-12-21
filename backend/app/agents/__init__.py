"""Agentes especialistas (pedidos, cobrança, garantia, fidelidade, logística, produtos, suporte) e o mapa RUNNERS.

Pacote: cada nome mora num submódulo; leia `agents.X` à vontade, mas troque no dono
(`agents.logistica.carrier_news`), senão quem chama não vê a troca."""

from __future__ import annotations

import sys
import types

# Ordem de import = ordem de registro das rotas (e do OpenAPI).
from . import nucleo, pedidos, cobranca_garantia, fidelidade, logistica, produtos, suporte  # noqa: F401

# Nome de topo -> submódulo dono. Leitura de `api.X` resolve no dono (sempre o valor atual);
# troca (monkeypatch) tem de ser feita no dono, senão não vale para quem chama.
_DONO = {
    **dict.fromkeys(('AgentResult', 'CLOCK_AGENTS', 'GROUNDING_RULES', 'extract_id', 'llm_synthesize'), 'nucleo'),
    **dict.fromkeys(('_STATUS_INTENTS', '_TRIVIAL_WORD_RE', '_is_trivial_lookup', '_order_followup', '_requested_status', 'change_order_status', 'load_order', 'run_order_agent'), 'pedidos'),
    **dict.fromkeys(('REPLACEMENT_INTENT_TERMS', 'order_replacement_chain', 'run_billing_agent', 'run_warranty_agent', 'wants_replacement'), 'cobranca_garantia'),
    **dict.fromkeys(('REDEMPTION_IDEMPOTENCY_WINDOW_SECONDS', 'REWARD_CATALOG', 'redeem_reward', 'run_loyalty_agent'), 'fidelidade'),
    **dict.fromkeys(('carrier_news', 'load_shipment', 'request_reschedule', 'run_logistics_agent'), 'logistica'),
    **dict.fromkeys(('NUMBER_WORDS', '_local_rank', '_stem', '_weighted_score', 'build_product_pipeline', 'build_product_rerank_pipeline', 'detect_category', 'parse_price_ceiling', 'run_product_agent', 'search_products', 'search_products_ranked'), 'produtos'),
    **dict.fromkeys(('KB_LIMIT_FOR_EVENT', 'RUNNERS', '_KB_TITLES', '_SCORE_FIELDS', '_kb_events', 'open_support_ticket', 'run_support_agent', 'search_kb'), 'suporte'),
}

# Nome importado -> submódulos que o usam. Leitura no pacote devolve o do primeiro; troca no pacote
# não alcançaria nenhum deles, então é recusada: troque em cada submódulo (ou no módulo de origem).
_IMPORTADOS = {
    'Any': ('nucleo', 'produtos'),
    'dataclass': ('nucleo',),
    'json': ('nucleo',),
    'perf_counter': ('cobranca_garantia', 'fidelidade', 'logistica', 'pedidos', 'produtos', 'suporte'),
    're': ('nucleo', 'pedidos', 'produtos'),
    'timedelta': ('fidelidade',),
}

class _Pacote(types.ModuleType):
    def __getattr__(self, nome):
        modulo = _DONO.get(nome) or (_IMPORTADOS.get(nome) or (None,))[0]
        if modulo is None:
            raise AttributeError(f"module {__name__!r} has no attribute {nome!r}")
        # the package's own submodule, not sys.modules: a re-import elsewhere must not cross the wires
        return getattr(self.__dict__[modulo], nome)

    def __setattr__(self, nome, valor):
        if nome in _DONO:
            raise AttributeError(
                f"{nome!r} mora em {__name__}.{_DONO[nome]}: troque lá, senão quem chama não vê a troca"
            )
        if nome in _IMPORTADOS:
            raise AttributeError(
                f"{nome!r} é importado por {', '.join(f'{__name__}.{m}' for m in _IMPORTADOS[nome])}: troque em cada um"
            )
        super().__setattr__(nome, valor)


sys.modules[__name__].__class__ = _Pacote
