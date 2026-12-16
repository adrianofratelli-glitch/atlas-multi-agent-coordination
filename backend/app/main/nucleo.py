"""Settings, limitadores, log, checagem de segurança, lifespan, app, CORS, contexto da requisição e handlers de erro."""

from __future__ import annotations

import json
import logging
import sys
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from time import perf_counter

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from .. import edge_guardrails, observability, resilience
from ..budget import BudgetExceeded
from ..config import get_settings
from ..database import DataStore, set_store
from ..llm import LLMGateway
from ..warmup import WarmupService
from ..orchestration import OrchestrationService
from ..rate_limit import SlidingWindowLimiter

logger = logging.getLogger("multi-agent-poc")

settings = get_settings()
limiter = SlidingWindowLimiter(settings.rate_limit_requests, settings.rate_limit_window_seconds)
compare_limiter = SlidingWindowLimiter(3, 60)
logging.basicConfig(level=logging.INFO, format="%(message)s")


def log(event: str, **fields) -> None:
    payload = {"event": event, **edge_guardrails.mask_log(fields)}
    logger.info(json.dumps(payload, default=str) if settings.log_json else f"{event} {fields}")


def validate_runtime_security(runtime_settings) -> None:
    """Fail startup on configurations that would expose demo credentials."""
    if runtime_settings.environment.lower() in {"development", "dev", "local"}:
        return
    if runtime_settings.jwt_secret == "desenvolvimento-inseguro-troque-este-segredo":
        raise RuntimeError("JWT_SECRET inseguro recusado fora de development")
    if runtime_settings.admin_api_key == "admin-demo":
        raise RuntimeError("ADMIN_API_KEY insegura recusada fora de development")
    if len(runtime_settings.jwt_secret) < 32 or len(runtime_settings.admin_api_key) < 24:
        raise RuntimeError("segredos de produção devem ter pelo menos 32/24 caracteres")
    if not runtime_settings.auth_required:
        raise RuntimeError("AUTH_REQUIRED deve permanecer ligado fora de development")
    if runtime_settings.demo_token_issuance_enabled:
        raise RuntimeError("DEMO_TOKEN_ISSUANCE_ENABLED deve estar desligado fora de development")
    if "*" in runtime_settings.cors_origin_list:
        raise RuntimeError("CORS_ORIGINS='*' é recusado fora de development")


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_runtime_security(settings)
    # Antes de criar qualquer client: os instrumentadores precisam existir na importação deles.
    trace_sink = observability.setup_tracing(settings.app_name)
    store = DataStore(settings)
    await store.connect()
    set_store(store)
    # DEMO_MODE nasce pronto; em Atlas o seed explícito também cria Search indexes.
    if store.memory:
        backend_dir = Path(__file__).resolve().parents[2]
        if str(backend_dir) not in sys.path:
            sys.path.insert(0, str(backend_dir))
        from seed import seed

        await seed(store, create_indexes=False)
    llm = LLMGateway(settings)
    app.state.orchestrator = OrchestrationService(store, llm, settings.global_turn_token_budget)
    app.state.warmup = WarmupService(store, app.state.orchestrator, has_llm=bool(llm.client) and not settings.demo_mode,
                                     cooldown_minutes=settings.warmup_cooldown_minutes)
    if settings.warmup_on_start:
        app.state.warmup.trigger()  # a demo já nasce aquecida; a UI dispara de novo quando abre (respeita o cooldown)
    log("startup", storage="memory" if store.memory else "mongodb_atlas", trace_sink=trace_sink,
        graceful_degradation=resilience.graceful_degradation(), tool_breaker=resilience.tool_breaker_enabled(),
        edge_guardrails=edge_guardrails.enabled())
    yield
    with suppress(Exception):
        if app.state.warmup._task:
            app.state.warmup._task.cancel()
    await store.close()


app = FastAPI(title="Multi-Agent PoV", version="1.3.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Admin-Key", "X-Request-Id"],
)


@app.middleware("http")
async def request_context(request: Request, call_next):
    request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
    request.state.request_id = request_id
    started = perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        log("request_error", request_id=request_id, path=request.url.path)
        raise
    response.headers["X-Request-Id"] = request_id
    log("request", request_id=request_id, path=request.url.path, status=response.status_code, duration_ms=round((perf_counter() - started) * 1000, 2))
    return response


@app.exception_handler(BudgetExceeded)
async def budget_handler(_: Request, exc: BudgetExceeded):
    return JSONResponse(status_code=429, content={"detail": f"Turno encerrado com resposta parcial: {exc}"})


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    request_id = getattr(request.state, "request_id", "unknown")
    log("unhandled_error", request_id=request_id, path=request.url.path, error=type(exc).__name__)
    return JSONResponse(
        status_code=500,
        content={
            "detail": "Falha interna ao processar o turno. Consulte o request_id nos logs.",
            "request_id": request_id,
        },
    )
