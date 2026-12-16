"""Token, turno de chat (síncrono e stream), modo degradado, warmup e reset da memória da demo."""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import suppress
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from .. import edge_guardrails, live_events, observability, resilience
from ..budget import BudgetExceeded
from ..database import DataStore, get_store
from ..metrics import metrics
from ..models import ChatRequest, ChatResponse, TokenRequest
from ..demo_reset import reset_customer_memory
from ..security import current_customer, issue_token, request_identity_key

from . import nucleo

@nucleo.app.post("/api/auth/token")
async def create_token(payload: TokenRequest, store: DataStore = Depends(get_store)):
    if not nucleo.settings.demo_token_issuance_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "emissão de token demo desabilitada")
    customer = await store.find_one("customers", {"customer_key": payload.customer_key})
    if not customer:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "identidade demo não encontrada")
    return {"access_token": issue_token(customer["customer_key"], nucleo.settings), "token_type": "bearer", "customer": {key: customer[key] for key in ("customer_key", "name", "area", "plan")}}


def _degraded_turn(payload: ChatRequest, customer: dict, reason: str) -> ChatResponse:
    """Degradação graciosa no topo: o turno falhou, mas o cliente recebe estado explícito (200),
    nunca um 500 mudo. É o padrão; SUPERVISOR_LEGACY_500=1 devolve o comportamento antigo."""
    return ChatResponse(
        conversation_id=payload.conversation_id or f"conv-{uuid.uuid4().hex[:12]}",
        response=resilience.degraded_reply("atendimento"),
        active_agent="supervisor", route_source="fallback", cache_hit=False,
        timeline=[], usage={}, suggestions=[],
        llm_calls=[], economics={}, degraded=True, degraded_reason=reason,
    )


async def _run_chat(request: Request, payload: ChatRequest, customer: dict) -> ChatResponse:
    """Um turno, com o mesmo deadline/degradação para /api/chat e /api/chat/stream."""
    async with metrics.track_route("chat"):
        with observability.span("turn", conversation_id=payload.conversation_id or "novo",
                                customer_key=customer["customer_key"], area=customer["area"]):
            try:
                response = await asyncio.wait_for(
                    request.app.state.orchestrator.run_turn(payload.message, customer, payload.conversation_id),
                    timeout=nucleo.settings.turn_deadline_seconds,
                )
            except TimeoutError as exc:
                await metrics.increment("turns.deadline_exceeded")
                if resilience.graceful_degradation():
                    return _degraded_turn(payload, customer, "deadline global do turno excedido")
                raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, "deadline global do turno excedido") from exc
            except (BudgetExceeded, HTTPException):
                raise
            except Exception as exc:  # noqa: BLE001 — por padrão, falha não vira 500 mudo
                if not resilience.graceful_degradation():
                    raise
                await metrics.increment("turns.degraded")
                nucleo.log("turn_degraded", error=type(exc).__name__, customer_key=customer["customer_key"])
                return _degraded_turn(payload, customer, type(exc).__name__)
            edge_guardrails.validate_response(ChatResponse, response)
            return response


@nucleo.app.post("/api/chat", response_model=ChatResponse)
async def chat(request: Request, payload: ChatRequest, customer: Annotated[dict, Depends(current_customer)]):
    if not nucleo.limiter.allow(request_identity_key(request, customer["customer_key"])):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "limite de requisições excedido")
    return await _run_chat(request, payload, customer)


@nucleo.app.post("/api/chat/stream")
async def chat_stream(request: Request, payload: ChatRequest, customer: Annotated[dict, Depends(current_customer)]):
    """O MESMO turno de /api/chat, com cada evento da timeline em SSE assim que nasce
    (`event: timeline`) e a resposta completa no fim (`event: result`, idêntica ao /api/chat)."""
    if not nucleo.limiter.allow(request_identity_key(request, customer["customer_key"])):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "limite de requisições excedido")
    queue: asyncio.Queue[tuple[str, object]] = asyncio.Queue()

    def on_event(event) -> None:
        if getattr(event, "replayed", False):
            return   # eventos de replay do cache chegam junto do resultado
        queue.put_nowait(("timeline", event.model_dump(mode="json")))

    async def run() -> None:
        try:
            with live_events.capture(on_event):
                response = await _run_chat(request, payload, customer)
            await queue.put(("result", response.model_dump(mode="json")))
        except HTTPException as exc:
            await queue.put(("error", {"status": exc.status_code, "message": str(exc.detail)}))
        except Exception as exc:  # noqa: BLE001
            await queue.put(("error", {"status": 500, "message": type(exc).__name__}))

    async def body():
        task = asyncio.create_task(run())
        try:
            yield ": connected\n\n"
            while True:
                try:
                    kind, data = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield f"event: {kind}\ndata: {json.dumps(data, default=str)}\n\n"
                if kind in ("result", "error"):
                    return
        finally:
            if not task.done():
                task.cancel()   # cliente desconectou: o turno não continua órfão
                with suppress(asyncio.CancelledError):
                    await task

    return StreamingResponse(body(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


@nucleo.app.post("/api/warmup")
async def warmup(request: Request):
    """Aquece o cache em segundo plano e responde na hora. Aberto de propósito (a UI chama ao abrir), e seguro:
    execução única por vez e no máximo uma a cada `warmup_cooldown_minutes`, então cliques/abas repetidos custam zero."""
    if not nucleo.limiter.allow(request_identity_key(request, "warmup")):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "limite de requisições excedido")
    return request.app.state.warmup.trigger()


@nucleo.app.post("/api/demo/reset")
async def demo_reset(request: Request, customer: Annotated[dict, Depends(current_customer)], store: DataStore = Depends(get_store)):
    """Desfaz o que a demo gravou NESTE cliente (customer_key do JWT, nunca do corpo) para repetir o roteiro.

    Fica liberado no banco da demo de propósito: é o botão "Reiniciar memória da demo" usado AO VIVO, e o
    escopo já é estreito (só o que o extrator/cache gravou para o cliente do token; nunca dado de negócio,
    cache global ou outro cliente). Fora da demo some junto com a emissão de token de demonstração
    (`DEMO_TOKEN_ISSUANCE_ENABLED=0`, obrigatório em produção). O reset COMPLETO é scripts/reset_demo.py.
    """
    if not nucleo.settings.demo_token_issuance_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "reset da demo desabilitado")
    if not nucleo.limiter.allow(request_identity_key(request, f"reset:{customer['customer_key']}")):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "limite de requisições excedido")
    return await reset_customer_memory(store, customer["customer_key"])
