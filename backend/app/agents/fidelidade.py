"""Agente de fidelidade: catálogo de recompensas e resgate idempotente."""

from __future__ import annotations

from datetime import timedelta
from time import perf_counter

from ..database import DataStore, as_aware, run_in_transaction_with_retry, utcnow
from ..guidance import customer_snapshot, format_options
from ..models import TimelineEvent
from ..policies import public_document
from ..decisions import build_decision_doc, record_decision
from ..router import normalize

from . import nucleo, pedidos

# Janela de deduplicação de resgate: um retry de rede plausível (timeout + reenvio) chega em
# segundos, não minutos; 20s cobre isso sem arriscar negar um segundo resgate genuinamente novo
# do mesmo item que o cliente peça pouco depois.
REDEMPTION_IDEMPOTENCY_WINDOW_SECONDS = 20

REWARD_CATALOG = {
    "frete gratis": ("frete grátis no próximo pedido", 300),
    "cupom de desconto": ("cupom de 10% de desconto", 500),
    "voucher": ("voucher de R$ 30", 500),
}


async def redeem_reward(store: DataStore, customer: dict, clean: dict, query: dict, reward_key: str,
                        conversation_id: str, started: float):
    """Resgate real (escrita restrita a `$inc` de pontos + comprovante + decisão, uma transação).
    Devolve (response, event)."""
    # resgate real: escrita restrita a $inc de pontos (nunca um valor arbitrário do modelo) + registro em
    # redemptions — mesmo padrão de segurança do order_agent (filtro reconstruído, campo aprovado só).
    label, cost = REWARD_CATALOG[reward_key]
    # Idempotência: um retry de rede no /api/chat (timeout do cliente, reenvio automático) reprocessa a
    # mesma intenção do zero. Sem esta checagem, um resgate idêntico dentro de uma janela curta debitaria
    # os pontos duas vezes — diferente da mudança de status do order_agent, que já é idempotente por
    # construção comparando o status desejado com o atual. Aqui não há "status atual" para comparar: o
    # sinal de "isso já aconteceu" é um resgate recente do MESMO cliente para a MESMA recompensa, no
    # mesmo espírito de `open_review` (idempotente por subject_id+action+status).
    recent_cutoff = utcnow() - timedelta(seconds=REDEMPTION_IDEMPOTENCY_WINDOW_SECONDS)
    recent_redemptions = await store.find_many(
        "redemptions",
        {"customer_key": customer["customer_key"], "reward": label, "status": "confirmado"},
        limit=5, sort=[("at", -1)],
    )
    duplicate = next((item for item in recent_redemptions if item.get("at") and as_aware(item["at"]) >= recent_cutoff), None)
    if duplicate:
        response = (
            f"Resgate confirmado: **{label}**, {duplicate['points_spent']} pontos debitados "
            f"(pedido de resgate idêntico já processado há poucos segundos — não debitei de novo)."
        )
        event = TimelineEvent(category="agent", title="Resgate de fidelidade (idempotência: repetição recente ignorada)", agent="loyalty_agent", collection="redemptions", op="read", filter=query, result=public_document(duplicate), duration_ms=(perf_counter() - started) * 1000)
        return response, event
    if clean["points"] < cost:
        faltam = cost - clean["points"]
        acessiveis = [f"**{lbl}** ({price} pontos)" for lbl, price in sorted(REWARD_CATALOG.values(), key=lambda item: item[1]) if clean["points"] >= price]
        alternativa = (" Com o saldo atual você já consegue: " + ", ".join(acessiveis) + "."
                       if acessiveis else " Assim que o saldo subir, eu processo o resgate na hora.")
        response = (f"Você tem {clean['points']} pontos e {label} custa {cost} — faltam {faltam} pontos."
                    + alternativa)
        await record_decision(store, build_decision_doc(
            action="loyalty_redemption_denied", subject_id=customer["customer_key"],
            customer_key=customer["customer_key"], agent="loyalty_agent",
            conversation_id=conversation_id,
            reasoning=f"Saldo de {clean['points']} pontos é insuficiente para '{label}' ({cost} pontos).",
            risk_factors=["saldo_insuficiente"],
            payload={"reward": label, "cost": cost, "balance": clean["points"]},
        ), severity="warning")
        event = TimelineEvent(category="agent", title="Resgate de fidelidade negado (saldo insuficiente)", agent="loyalty_agent", collection="loyalty_accounts", op="read", filter=query, result=clean, duration_ms=(perf_counter() - started) * 1000)
        return response, event
    redemption = {"redemption_id": f"RDM-{customer['customer_key'].upper()}-{int(started)}", "customer_key": customer["customer_key"], "reward": label, "points_spent": cost, "status": "confirmado", "at": utcnow()}
    # Três escritas, uma transação: débito dos pontos, comprovante e decisão. É a mais
    # crítica das quatro — um débito sem comprovante é saldo que sumiu sem explicação.
    #
    # Duplo clique REAL (medido no Atlas, banco *_test): a checagem de repetição acima roda fora
    # da transação, então três requisições em voo liam "nenhum resgate recente" juntas e brigavam
    # pelo mesmo `loyalty_accounts` até estourar o retry de WriteConflict (HTTP 500). Por isso a
    # checagem se repete DENTRO da transação: o WriteConflict serializa os concorrentes, e quem
    # repete enxerga o resgate já confirmado e devolve o mesmo comprovante sem debitar. O débito
    # ainda exige saldo no próprio filtro (`points >= cost`), então nunca fica negativo.
    async def _write(tx):
        repeated = await store.find_one("redemptions", {
            "customer_key": customer["customer_key"], "reward": label, "status": "confirmado",
            "at": {"$gte": recent_cutoff}}, session=tx)
        if repeated:
            return repeated
        debited = await store.update_one("loyalty_accounts", {**query, "points": {"$gte": cost}},
                                         {"$inc": {"points": -cost}}, session=tx)
        if not debited:
            return "insufficient"
        await store.insert_one("redemptions", redemption, session=tx)
        await record_decision(store, build_decision_doc(
            action="loyalty_redemption", subject_id=redemption["redemption_id"],
            customer_key=customer["customer_key"], agent="loyalty_agent",
            conversation_id=conversation_id,
            reasoning=f"Saldo de {clean['points']} pontos cobre o custo de {cost} de '{label}'.",
            payload={"reward": label, "points_spent": cost, "balance_after": clean["points"] - cost},
        ), session=tx)
        return None
    outcome = await run_in_transaction_with_retry(store, _write, max_attempts=6)
    if isinstance(outcome, dict):
        response = (
            f"Resgate confirmado: **{label}**, {outcome['points_spent']} pontos debitados "
            f"(pedido de resgate idêntico já processado há poucos segundos — não debitei de novo)."
        )
        event = TimelineEvent(category="agent", title="Resgate de fidelidade (idempotência: repetição concorrente ignorada)", agent="loyalty_agent", collection="redemptions", op="read", filter=query, result=public_document(outcome), duration_ms=(perf_counter() - started) * 1000)
        return response, event
    if outcome == "insufficient":
        response = f"O saldo mudou durante o pedido e não cobre mais {label} ({cost} pontos); nada foi debitado."
        event = TimelineEvent(category="agent", title="Resgate de fidelidade não efetivado (saldo mudou)", agent="loyalty_agent", collection="loyalty_accounts", op="read", filter=query, result={}, duration_ms=(perf_counter() - started) * 1000)
        return response, event
    response = f"Resgate confirmado: **{label}**, {cost} pontos debitados. Saldo restante: {clean['points'] - cost} pontos."
    event = TimelineEvent(category="agent", title="Resgate de fidelidade confirmado", agent="loyalty_agent", collection="redemptions", op="write", filter=query, result=redemption, duration_ms=(perf_counter() - started) * 1000)
    return response, event


async def run_loyalty_agent(store: DataStore, message: str, customer: dict, llm=None, budget=None, agent_doc=None, scope_hint: str = "", context: dict | None = None) -> nucleo.AgentResult:
    started = perf_counter()
    query = {"customer_key": customer["customer_key"]}
    account = await store.find_one("loyalty_accounts", query)
    clean = public_document(account)
    if not clean:
        snapshot = await customer_snapshot(store, customer)
        response = ("Não encontrei uma conta de fidelidade ativa para a sua identidade."
                    + (format_options(snapshot, exclude={"loyalty"})
                       or " Se você acabou de aderir ao programa, o saldo aparece no próximo ciclo."))
        event = TimelineEvent(category="agent", title="Consulta de fidelidade", agent="loyalty_agent", collection="loyalty_accounts", op="read", filter=query, result=[], duration_ms=(perf_counter() - started) * 1000)
        return nucleo.AgentResult(response, event)

    normalized = normalize(message)
    from ..tools import _wants
    # Mesmo portão das tools: "quanto custa o voucher?" é pergunta, não pedido de resgate.
    reward_key = next((key for key in REWARD_CATALOG if _wants(message, (key,))), None)
    wants_redemption = any(term in normalized for term in ("resgatar", "resgate", "trocar meus pontos", "usar pontos", "usar meus pontos"))
    if reward_key is None and wants_redemption and not any(term in normalized for term in ("produto", "catalogo", "presente")):
        # Pediu resgate de algo que NÃO existe na tabela de recompensas. Em vez de deixar o
        # modelo improvisar um caminho ("acesse a seção de resgate no app" — que não existe),
        # devolve o catálogo real com o custo de cada item e a distância até ele.
        pontos = clean["points"]
        linhas = []
        for label, cost in sorted(REWARD_CATALOG.values(), key=lambda item: item[1]):
            marcador = "✓ disponível" if pontos >= cost else f"faltam {cost - pontos} pontos"
            linhas.append(f"- **{label}** — {cost} pontos ({marcador})")
        response = (
            f"Esse item não faz parte da tabela de recompensas do programa. "
            f"Você tem **{pontos} pontos** (tier {clean['tier']}), e o que dá para resgatar hoje é:\n"
            + "\n".join(linhas)
            + "\n\nSe preferir, eu também busco um produto do catálogo dentro do seu saldo."
        )
        event = TimelineEvent(category="agent", title="Resgate fora da tabela de recompensas (catálogo real apresentado)", agent="loyalty_agent", collection="loyalty_accounts", op="read", filter=query, result=clean, duration_ms=(perf_counter() - started) * 1000)
        return nucleo.AgentResult(response, event)
    if reward_key:
        from ..hitl import load_policies, matching_policy
        label, cost = REWARD_CATALOG[reward_key]
        policy = matching_policy(await load_policies(store), "redeem_reward",
                                 {"reward": reward_key, "points": cost, "balance": clean["points"]})
        if policy:
            event = TimelineEvent(category="agent", title="Resgate sujeito a aprovação humana (política hitl_policies)",
                                  agent="loyalty_agent", collection="loyalty_accounts", op="read", filter=query,
                                  result=clean, duration_ms=(perf_counter() - started) * 1000)
            result = nucleo.AgentResult(f"O resgate de {label} precisa da aprovação de um analista; por enquanto nada foi debitado.", event)
            result.pending_action = {"tool": "redeem_reward", "agent": "loyalty_agent", "args": {"reward": reward_key},
                                     "facts": {"points": cost}, "policy_id": policy.get("policy_id"),
                                     "reason": policy.get("reason", "")}
            return result
        response, event = await redeem_reward(store, customer, clean, query, reward_key,
                                              (context or {}).get("conversation_id", ""), started)
        return nucleo.AgentResult(response, event)

    benefits = ", ".join(clean["tier_benefits"]) if clean["tier_benefits"] else "nenhum benefício adicional no tier atual"
    response = f"Você tem **{clean['points']} pontos**, tier **{clean['tier']}**. Benefícios: {benefits}."
    trivial = pedidos._is_trivial_lookup(message, max_words=2)
    synthesized = None if trivial else await nucleo.llm_synthesize(llm, agent_doc, budget, message, clean, "O cliente pode perguntar qualquer coisa sobre pontos, tier ou benefícios — responda com base no documento acima, nunca invente pontuação ou benefício que não esteja nele." + scope_hint)
    title = "Consulta de fidelidade" + (" (resposta sintetizada pelo modelo)" if synthesized else " (modo econômico, sem chamada ao modelo)" if trivial else "")
    event = TimelineEvent(category="agent", title=title, agent="loyalty_agent", collection="loyalty_accounts", op="read", filter=query, result=clean, duration_ms=(perf_counter() - started) * 1000)
    wants_redeem_product = any(term in normalized for term in ("resgatar", "trocar meus pontos", "usar pontos"))
    if wants_redeem_product:
        return nucleo.AgentResult(synthesized or response, event, "product_agent", "cliente quer usar pontos de fidelidade para resgatar um produto do catálogo")
    return nucleo.AgentResult(synthesized or response, event)
