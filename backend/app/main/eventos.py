"""Feed ao vivo de handoffs (teto de assinantes), eventos, métricas, economia, Prometheus, saúde e liveness."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import suppress
from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request, status
from starlette.background import BackgroundTask
from fastapi.responses import JSONResponse, Response, StreamingResponse
from .. import usage_ts
from ..database import DataStore, get_store, utcnow
from ..metrics import metrics
from ..security import current_customer, require_admin

from . import nucleo

logger = logging.getLogger("multi-agent-poc")

# Teto de assinantes do feed ao vivo (ADR-009): cada assinante abre um change stream (um cursor
# no servidor). Sem teto, abas esquecidas ou um cliente hostil abriam cursores sem limite.
MAX_HANDOFF_SUBSCRIBERS = int(os.getenv("MAX_HANDOFF_SUBSCRIBERS", "100"))
MAX_HANDOFF_SUBSCRIBERS_PER_CUSTOMER = int(os.getenv("MAX_HANDOFF_SUBSCRIBERS_PER_CUSTOMER", "5"))
_handoff_subscribers: dict[str, int] = {}


def _subscribe(customer_key: str) -> bool:
    total = sum(_handoff_subscribers.values())
    if total >= MAX_HANDOFF_SUBSCRIBERS or _handoff_subscribers.get(customer_key, 0) >= MAX_HANDOFF_SUBSCRIBERS_PER_CUSTOMER:
        return False
    _handoff_subscribers[customer_key] = _handoff_subscribers.get(customer_key, 0) + 1
    return True


class _Subscription:
    """Liberação idempotente: chamada no fim do gerador E na BackgroundTask da resposta (se o
    cliente cai antes do gerador começar, o `finally` dele nunca roda)."""

    def __init__(self, customer_key: str):
        self.customer_key, self.released = customer_key, False

    def release(self) -> None:
        if not self.released:
            self.released = True
            _unsubscribe(self.customer_key)


def _unsubscribe(customer_key: str) -> None:
    left = _handoff_subscribers.get(customer_key, 0) - 1
    if left > 0:
        _handoff_subscribers[customer_key] = left
    else:
        _handoff_subscribers.pop(customer_key, None)


async def handoff_event_stream(request: Request, store: DataStore, customer_key: str, heartbeat_seconds: float = 15,
                               subscription: "_Subscription | None" = None):
    """Adapt the Change Stream to SSE with immediate confirmation and heartbeats."""
    try:
        async for chunk in _handoff_event_stream(request, store, customer_key, heartbeat_seconds):
            yield chunk
    finally:
        if subscription is not None:
            subscription.release()


async def _handoff_event_stream(request: Request, store: DataStore, customer_key: str, heartbeat_seconds: float = 15):
    queue: asyncio.Queue[tuple[str, object | None]] = asyncio.Queue()

    async def pump_handoffs() -> None:
        try:
            async for event in store.watch_handoffs(customer_key):
                await queue.put(("event", event))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await queue.put(("error", exc))
        finally:
            await queue.put(("done", None))

    pump = asyncio.create_task(pump_handoffs())
    try:
        # Confirm immediately and keep proxies/browsers alive while the stream is idle.
        yield ": connected\n\n"
        while not await request.is_disconnected():
            try:
                kind, payload = await asyncio.wait_for(queue.get(), timeout=heartbeat_seconds)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            if kind == "event" and isinstance(payload, dict) and "_resync" in payload:
                # histórico perdido/invalidate: a UI relê /api/handoffs em vez de perder eventos
                yield f"event: resync\ndata: {json.dumps({'reason': str(payload['_resync'])[:80]})}\n\n"
            elif kind == "event":
                yield f"data: {json.dumps(payload, default=str)}\n\n"
            elif kind == "error":
                nucleo.log("change_stream_error", customer_key=customer_key, error=type(payload).__name__)
                break
            else:
                break
    finally:
        pump.cancel()
        with suppress(asyncio.CancelledError):
            await pump


@nucleo.app.get("/api/events/stream")
async def events_stream(request: Request, customer: Annotated[dict, Depends(current_customer)], store: DataStore = Depends(get_store)):
    """Feed ao vivo de coordenação: Change Stream do Atlas em agent_handoffs, via SSE."""
    if not _subscribe(customer["customer_key"]):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "limite de feeds ao vivo abertos atingido; feche uma aba ou tente de novo")
    subscription = _Subscription(customer["customer_key"])
    return StreamingResponse(
        handoff_event_stream(request, store, customer["customer_key"], subscription=subscription),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        background=BackgroundTask(subscription.release),
    )


@nucleo.app.get("/api/metrics")
async def get_metrics(_: dict = Depends(current_customer), store: DataStore = Depends(get_store)):
    snapshot = metrics.snapshot()
    # Economia agregada no servidor a partir da time series (ADR-008); sem ela, o snapshot em
    # processo de sempre continua respondendo.
    try:
        snapshot["llm_usage"] = await usage_ts.usage_report(store, 24)
    except Exception:  # noqa: BLE001
        snapshot["llm_usage"] = {"source": "in_process", "window_hours": 24}
    return snapshot


@nucleo.app.get("/api/economics")
async def get_economics(hours: int = Query(24, ge=1, le=usage_ts.MAX_WINDOW_HOURS),
                        _: dict = Depends(current_customer), store: DataStore = Depends(get_store)):
    """Custo por agente por hora e economia do cache, por janela (time series `llm_usage_ts`)."""
    try:
        return await usage_ts.usage_report(store, hours)
    except Exception:  # noqa: BLE001 — leitura falhou: caminho anterior (contadores em processo)
        logger.warning("llm_usage_ts ilegível; devolvendo contadores em processo", exc_info=True)
        return {"source": "in_process", "window_hours": hours, "metrics": metrics.snapshot()}


@nucleo.app.get("/metrics", include_in_schema=False, dependencies=[Depends(require_admin)])
async def prometheus_metrics():
    return Response(metrics.prometheus(), media_type="text/plain; version=0.0.4")


@nucleo.app.get("/api/health")
async def health(store: DataStore = Depends(get_store)):
    try:
        await store.ping()
        agents_count, handoffs_count, traces_count = await asyncio.gather(
            store.count("agent_registry", {"active": True}, brain=True), store.count("agent_handoffs"), store.count("agent_traces")
        )
        return {"status": "ok", "storage": "memory-demo" if store.memory else "mongodb-atlas", "mongodb": True, "anthropic_configured": bool(nucleo.settings.anthropic_api_key), "counts": {"agents": agents_count, "handoffs": handoffs_count, "traces": traces_count}, "at": utcnow()}
    except Exception:
        logger.warning("healthcheck storage unavailable", exc_info=True)
        return JSONResponse(status_code=503, content={"status": "degraded", "mongodb": False})


@nucleo.app.get("/health/live")
async def liveness():
    return {"status": "alive"}
