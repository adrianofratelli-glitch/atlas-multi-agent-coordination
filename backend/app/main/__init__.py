"""None"""

from __future__ import annotations

import sys
import types

# Ordem de import = ordem de registro das rotas (e do OpenAPI). Não ordene.
# isort: off
from . import nucleo  # noqa: F401
from . import conversa  # noqa: F401
from . import consultas  # noqa: F401
from . import eventos  # noqa: F401
from . import admin  # noqa: F401
from . import demo  # noqa: F401
# isort: on

# Nome de topo -> submódulo dono. Leitura de `api.X` resolve no dono (sempre o valor atual);
# troca (monkeypatch) tem de ser feita no dono, senão não vale para quem chama.
_DONO = {
    **dict.fromkeys(('app', 'budget_handler', 'compare_limiter', 'lifespan', 'limiter', 'log', 'request_context', 'settings', 'unhandled_error_handler', 'validate_runtime_security'), 'nucleo'),
    **dict.fromkeys(('_degraded_turn', '_run_chat', 'chat', 'chat_stream', 'create_token', 'demo_reset', 'warmup'), 'conversa'),
    **dict.fromkeys(('INSPECTOR_COLLECTIONS', 'agents', 'decisions', 'demo_scenarios', 'guardrails', 'handoffs', 'inspector', 'latest_conversation', 'memory', 'my_reviews'), 'consultas'),
    **dict.fromkeys(('MAX_HANDOFF_SUBSCRIBERS', 'MAX_HANDOFF_SUBSCRIBERS_PER_CUSTOMER', '_Subscription', '_handoff_event_stream', '_handoff_subscribers', '_subscribe', '_unsubscribe', 'events_stream', 'get_economics', 'get_metrics', 'handoff_event_stream', 'health', 'liveness', 'prometheus_metrics'), 'eventos'),
    **dict.fromkeys(('approve_candidate', 'compare_architectures', 'continue_review_turn', 'eval_runs', 'graph_topology', 'hitl_policies', 'latest_blackboard', 'pending_reviews', 'resolve_pending_review', 'tool_catalog', 'typed_memory', 'update_agent', 'update_hitl_policy'), 'admin'),
    **dict.fromkeys(('a2a_agent_card', 'a2a_single_agent_card', 'demo_crash_resume'), 'demo'),
}

# Nome importado -> submódulos que o usam. Leitura no pacote devolve o do primeiro; troca no pacote
# não alcançaria nenhum deles, então é recusada: troque em cada submódulo (ou no módulo de origem).
_IMPORTADOS = {
    'Annotated': ('admin', 'consultas', 'conversa', 'demo', 'eventos'),
    'BackgroundTask': ('eventos',),
    'CORSMiddleware': ('nucleo',),
    'Depends': ('admin', 'consultas', 'conversa', 'demo', 'eventos'),
    'FastAPI': ('nucleo',),
    'HTTPException': ('admin', 'consultas', 'conversa', 'demo', 'eventos'),
    'JSONResponse': ('demo', 'eventos', 'nucleo'),
    'Path': ('nucleo',),
    'Query': ('admin', 'consultas', 'eventos'),
    'Request': ('admin', 'conversa', 'demo', 'eventos', 'nucleo'),
    'Response': ('eventos',),
    'StreamingResponse': ('conversa', 'eventos'),
    'asynccontextmanager': ('nucleo',),
    'asyncio': ('admin', 'conversa', 'eventos'),
    'json': ('conversa', 'eventos', 'nucleo'),
    'logging': ('eventos', 'nucleo'),
    'os': ('eventos',),
    'perf_counter': ('nucleo',),
    'status': ('admin', 'consultas', 'conversa', 'demo', 'eventos'),
    'suppress': ('conversa', 'eventos', 'nucleo'),
    'sys': ('nucleo',),
    'uuid': ('conversa', 'demo', 'nucleo'),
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
