"""Orquestração do turno multi-agente como um StateGraph do LangGraph.

`OrchestrationService.run_turn` era uma função linear de ~200 linhas com
múltiplos `return` antecipados (bloqueado pelo guardrail, fanout, fora de
escopo, cache hit, cadeia completa de handoff). Isto reorganiza o MESMO
comportamento em nós de grafo com checkpoint nativo (`MongoDBSaver`,
`thread_id=<customer_key>:<conversation_id>`), sem tocar a lógica de roteamento, guardrail,
cascata semântica, orçamento ou segurança — que continuam em
`router.py`/`guardrails.py`/`cascade.py`/`budget.py`, chamadas pelos nós
exatamente como antes.

A instância de `OrchestrationService` (que carrega `store`/`llm`/orçamento
global) e os métodos que já existiam nela (`_route_with_llm`, `_run_fanout`,
`_update_conversation`, `_persist_trace`, `_response`, `_usage`) são
reaproveitados via `config["configurable"]["service"]` — não fazem parte do
estado do grafo porque carregam um client HTTP e uma conexão de banco, que
não fazem sentido serializados num checkpoint.
"""

from __future__ import annotations

import sys
import types

# Ordem de import = ordem de registro das rotas (e do OpenAPI).
from . import estado, nos_entrada, nos_decisao, cadeia, salto, repasse, aprovacao, execucao  # noqa: F401

# Nome de topo -> submódulo dono. Leitura de `api.X` resolve no dono (sempre o valor atual);
# troca (monkeypatch) tem de ser feita no dono, senão não vale para quem chama.
_DONO = {
    **dict.fromkeys(('TurnState', '_no_id', '_svc', 'metrics'), 'estado'),
    **dict.fromkeys(('_record_collection_metrics', '_route_after_fanout_check', '_route_after_guardrail', '_runner_keys', 'n_blocked', 'n_fanout', 'n_fanout_check', 'n_guardrail', 'n_ingest', 'n_memory_extract'), 'nos_entrada'),
    **dict.fromkeys(('TOPIC_BY_AGENT', '_confirmed_out_of_scope', '_next_steps', '_route_after_cache', '_route_after_decide', 'n_cache_hit', 'n_cache_lookup', 'n_decide', 'n_out_of_scope'), 'nos_decisao'),
    **dict.fromkeys(('_handoff_targets', '_opening_batch', 'n_chain_prepare'), 'cadeia'),
    **dict.fromkeys(('n_agent_hop',), 'salto'),
    **dict.fromkeys(('MAX_PARALLEL', '_parallel_companions', '_record_handoff', '_route_after_hop', 'n_advance'), 'repasse'),
    **dict.fromkeys(('APPROVING_DECISIONS', 'decision_from_review', 'n_apply_approved', 'n_approval', 'n_consolidate', 'n_finalize'), 'aprovacao'),
    **dict.fromkeys(('CHECKPOINT_TTL_SECONDS', 'SimulatedCrash', '_CHECKPOINT_CLIENT', '_GRAPH', '_build_graph', '_paused_output', 'checkpoint_thread_id', 'continue_thread', 'get_graph', 'resume_after_crash', 'resume_turn', 'run_turn'), 'execucao'),
}

# Nome importado -> submódulos que o usam. Leitura no pacote devolve o do primeiro; troca no pacote
# não alcançaria nenhum deles, então é recusada: troque em cada submódulo (ou no módulo de origem).
_IMPORTADOS = {
    'END': ('execucao',),
    'JsonPlusSerializer': ('execucao',),
    'MemorySaver': ('execucao',),
    'MongoDBSaver': ('execucao',),
    'Optional': ('estado',),
    'StateGraph': ('execucao',),
    'SyncMongoClient': ('execucao',),
    'TypedDict': ('estado',),
    'asyncio': ('nos_entrada', 'salto'),
    'perf_counter': ('aprovacao', 'execucao', 'nos_decisao', 'nos_entrada'),
    'uuid': ('execucao', 'nos_entrada'),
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
