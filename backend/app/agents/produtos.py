"""Agente de produtos: ranking local, pipeline de busca e rerank."""

from __future__ import annotations

import re
from time import perf_counter
from typing import Any

from ..database import DataStore
from ..memory import active_budget
from ..models import TimelineEvent
from ..policies import public_document
from ..router import CATEGORY_KEYWORDS, normalize

from . import nucleo

def _weighted_score(relevance: float, rating: float, stock: int) -> float:
    """Relevância pesa mais, mas nota e disponibilidade desempatam — igual a um ranking real de e-commerce."""
    return round(0.55 * relevance + 0.30 * (rating / 5.0) + 0.15 * min(stock, 20) / 20.0, 4)


def _stem(word: str) -> str:
    """Singular/plural aproximado em pt-BR: 'fones' e 'fone' precisam casar na busca local."""
    if len(word) > 4 and word.endswith("oes"):
        return word[:-3] + "ao"
    if len(word) > 3 and word.endswith("s"):
        return word[:-1]
    return word


def _local_rank(items: list[dict], query: str, fields: tuple[str, ...]) -> list[dict]:
    words = {_stem(word) for word in normalize(query).split() if len(word) > 2}
    scored = []
    for item in items:
        haystack_words = {_stem(word) for word in normalize(" ".join(str(item.get(field, "")) for field in fields)).split()}
        matches = len(words & haystack_words)
        relevance = matches / max(len(words), 1)
        weighted = _weighted_score(relevance, item.get("rating", 4.0), item.get("stock", 10))
        scored.append({**item, "local_score": matches, "weighted_score": weighted})
    scored.sort(key=lambda item: item["weighted_score"], reverse=True)
    return scored


NUMBER_WORDS = {"um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10}


def detect_category(message: str) -> str | None:
    normalized = normalize(message)
    words = {_stem(word) for word in normalized.split()}
    for keyword, category in CATEGORY_KEYWORDS.items():
        if keyword in words:
            return category
    return None


def parse_price_ceiling(message: str) -> float | None:
    """Extrai teto de preço tanto em dígitos (R$ 350) quanto por extenso (até mil reais, até dois mil)."""
    normalized = normalize(message)
    digit_prices = [float(value.replace(",", ".")) for value in re.findall(r"(?:r\$\s*)?(\d+[.,]?\d*)\s*(?:reais|mil)?", normalized) if value]
    word_match = re.search(r"\b(um|uma|dois|duas|tres|quatro|cinco|seis|sete|oito|nove|dez)?\s*mil\b", normalized)
    if word_match:
        multiplier = NUMBER_WORDS.get(word_match.group(1), 1)
        return float(multiplier * 1000)
    if digit_prices:
        return min(digit_prices)
    return None


def build_product_pipeline(message: str, max_price: float | None = None, category: str | None = None) -> list[dict]:
    """Busca de catálogo no Atlas. O teto de preço entra no `filter` do $vectorSearch (pré-filtro nativo:
    o ANN só percorre vetores que passam nele), montado em Python — nem o modelo nem o texto do prompt
    conseguem ignorá-lo. Todo campo usado aqui precisa ser `filter` em PRODUCTS_VECTOR_INDEX_DEFINITION."""
    vector_filter: dict[str, Any] = {"active": True}
    if max_price is not None:
        vector_filter["price"] = {"$lte": max_price}
    if category:
        vector_filter["category"] = category
    return [
        {"$vectorSearch": {"index": "products_autoembed_v1", "path": "search_text", "query": {"text": message}, "model": "voyage-4", "filter": vector_filter, "numCandidates": 50, "limit": 8}},
        {"$addFields": {"relevance": {"$meta": "vectorSearchScore"}}},
        {"$addFields": {"weighted_score": {"$add": [
            {"$multiply": [0.55, "$relevance"]},
            {"$multiply": [0.30, {"$divide": ["$rating", 5.0]}]},
            {"$multiply": [0.15, {"$divide": [{"$min": ["$stock", 20]}, 20.0]}]},
        ]}}},
        {"$sort": {"weighted_score": -1}},
        {"$limit": 4},
        {"$project": {"_id": 0, "sku": 1, "name": 1, "category": 1, "price": 1, "rating": 1, "stock": 1, "relevance": 1, "weighted_score": 1}},
    ]


def build_product_rerank_pipeline(message: str, max_price: float | None, category: str | None,
                                  rerank: dict) -> list[dict]:
    """Mesma busca e MESMA ponderação de negócio, com o score do $rerank no lugar da relevância
    vetorial. O $rerank recebe os 8 candidatos do $vectorSearch (já filtrados por preço/categoria
    no servidor) e roda depois dele; ADR-007."""
    from ..atlas_compat import RerankConfig, build_rerank_stages

    base = build_product_pipeline(message, max_price, category)
    stages = build_rerank_stages(message, ["name", "search_text"],
                                 RerankConfig(enabled=True, model=rerank["model"], pool=8, top_n=8))[:3]
    rest = [{"$addFields": {"relevance": "$rerank_score"}}
            if st == {"$addFields": {"relevance": {"$meta": "vectorSearchScore"}}} else st for st in base[1:]]
    return [base[0], *stages, *rest]


async def search_products_ranked(store: DataStore, message: str, max_price: float | None = None,
                                 category: str | None = None, agent_doc: dict | None = None) -> tuple[list[dict], dict]:
    """(produtos, rerank_info). `$rerank` só se `agent_registry.product_agent.retrieval.rerank`
    estiver ligado; recusa do servidor = no-op (pipeline sem rerank) e fica lembrada 5 min."""
    from ..retrieval import _capabilities, rerank_config

    rr, _ = rerank_config(agent_doc)
    info = {"enabled": rr["enabled"], "model": rr["model"], "status": "off", "ms": None,
            "preview": rr["model"].startswith("rerank-3")}
    if not store.memory:
        if rr["enabled"] and _capabilities.usable("rerank_products"):
            started = perf_counter()
            try:
                cursor = await store._collection("products_catalog").aggregate(
                    build_product_rerank_pipeline(message, max_price, category, rr))
                items = await cursor.to_list(None)
                info.update(status="ran", ms=round((perf_counter() - started) * 1000, 1))
                _capabilities.record_success("rerank_products")
                return items, info
            except Exception as exc:  # noqa: BLE001 — $rerank recusado → pipeline sem rerank
                _capabilities.record_failure("rerank_products", exc)
                info["status"] = "unavailable"
        elif rr["enabled"]:
            info["status"] = "unavailable"
        try:
            cursor = await store._collection("products_catalog").aggregate(build_product_pipeline(message, max_price, category))
            return await cursor.to_list(None), info
        except Exception:
            pass
    elif rr["enabled"]:
        info["status"] = "unavailable"
    products = await store.find_many("products_catalog", {"active": True}, limit=100)
    if category:
        products = [item for item in products if item["category"] == category]
    if max_price is not None:
        products = [item for item in products if item["price"] <= max_price]
    return [public_document(item) for item in _local_rank(products, message, ("name", "category", "search_text"))[:4]], info


async def search_products(store: DataStore, message: str, max_price: float | None = None, category: str | None = None) -> list[dict]:
    products, _ = await search_products_ranked(store, message, max_price, category)
    return products


async def run_product_agent(store: DataStore, message: str, customer: dict, llm=None, budget=None, agent_doc=None, scope_hint: str = "", context: dict | None = None) -> nucleo.AgentResult:
    started = perf_counter()
    budget_brl = await active_budget(store, customer["customer_key"])
    category = detect_category(message)
    explicit_price = parse_price_ceiling(message)
    memory_bias = budget_brl is not None and explicit_price is None
    max_price = explicit_price if explicit_price is not None else (budget_brl if memory_bias else (350.0 if "mais barato" in normalize(message) else None))
    # Limite duro: o teto da memória, ou um teto dito na mensagem que seja igual/mais estrito que ele. Só um teto
    # explícito MAIS FOLGADO que o da memória (o cliente pedindo, agora, algo mais caro) pode ser relaxado.
    hard_ceiling = budget_brl is not None and max_price is not None and max_price <= budget_brl
    products, rerank_info = await search_products_ranked(store, message, max_price, category, agent_doc=agent_doc)
    if not products and category and not hard_ceiling:
        # teto de preço PEDIDO NA MENSAGEM pode ter zerado a categoria certa; melhor mostrar algo da categoria
        # do que nada. O orçamento da memória do cliente é limite duro: nunca é relaxado em silêncio.
        products = await search_products(store, message, None, category)
    if not products and not category:
        # pergunta totalmente fora do script (ex. "o que vocês têm de bom pra presentear alguém"): dá pro
        # modelo o catálogo inteiro ativo pra ele raciocinar, em vez de simplesmente desistir.
        catalog = await store.find_many("products_catalog", {"active": True}, limit=100)
        if hard_ceiling:
            catalog = [item for item in catalog if item["price"] <= max_price]
        products = [public_document(item) for item in _local_rank(catalog, message, ("name", "category", "search_text"))[:6]]
    if products:
        lines = [f"- **{item['name']}** — R$ {item['price']:.2f} · ★{item.get('rating', '—')} · {item.get('stock', 0)} em estoque" for item in products[:3]]
        response = "Encontrei estas opções no catálogo:\n" + "\n".join(lines)
        if memory_bias:
            response += f"\n\n(Levei em conta o seu orçamento de até R$ {budget_brl:.2f}.)"
    elif category:
        # Sem opção na categoria+orçamento: diz o que existe de fato na categoria em vez
        # de encerrar. As faixas vêm de query, não de estimativa.
        disponiveis = await search_products(store, message, None, category)
        if disponiveis:
            faixa = min(item["price"] for item in disponiveis)
            response = (f"Não encontrei nada na categoria {category} dentro desse orçamento. "
                        f"A opção ativa mais barata da categoria sai por R$ {faixa:.2f} — "
                        f"quer que eu mostre, ou prefere que eu procure em outra categoria?")
        else:
            response = (f"A categoria {category} está sem itens ativos no catálogo agora. "
                        "Me diga o uso que você tem em mente que eu procuro uma alternativa.")
    else:
        categorias = sorted({item.get("category") for item in await store.find_many(
            "products_catalog", {"active": True}, limit=100) if item.get("category")})
        sugestao = (" O catálogo ativo tem: " + ", ".join(categorias[:8]) + "."
                    if categorias else "")
        response = ("Não achei uma opção compatível com o que você descreveu."
                    + sugestao + " Me diga o uso ou uma faixa de preço que eu refino a busca.")
    synthesized = await nucleo.llm_synthesize(
        llm, agent_doc, budget, message, products,
        "Escolha e recomende só produtos desta lista (nunca invente um SKU/preço fora dela). Se nada da lista "
        "atender o pedido, diga honestamente e sugira o mais próximo disponível, explicando a diferença. Você "
        "é o agente de PRODUTOS: se a mensagem menciona um defeito, isso já foi tratado por outro agente antes "
        "de chegar até você — não pergunte de novo qual produto teve defeito, só recomende a alternativa.",
    )
    search_filter: dict[str, Any] = {"active": True}
    if category:
        search_filter["category"] = category
    if max_price is not None:
        search_filter["price"] = {"$lte": max_price}
    event = TimelineEvent(category="agent", title="Recomendação com ranking ponderado (relevância + nota + estoque)" + (" + modelo" if synthesized else ""), agent="product_agent", collection="products_catalog", op="vectorSearch", filter=search_filter, result=products[:3], duration_ms=(perf_counter() - started) * 1000)
    events = [event]
    if rerank_info["enabled"]:
        events.append(TimelineEvent(
            category="agent", agent="product_agent", collection="products_catalog", op="vectorSearch",
            title=(f"$rerank no catálogo · {rerank_info['model']}" + (" (Public Preview)" if rerank_info["preview"] else "")
                   if rerank_info["status"] == "ran" else "$rerank indisponível — ranking vetorial mantido"),
            filter={"model": rerank_info["model"], "status": rerank_info["status"]},
            result={"ordem": [item.get("sku") for item in products[:4]]}, duration_ms=rerank_info["ms"] or 0))
    if memory_bias:
        events.append(TimelineEvent(category="memory", title="Viés aplicado a partir da memória do cliente", agent="product_agent", collection="customer_memory", filter={"customer_key": customer["customer_key"], "max_price_brl": {"$gt": 0}}, result={"max_price_brl": budget_brl}))
    final_response = synthesized or response
    # 3º hop da cadeia: cliente já pediu diagnóstico (support_agent) e recomendação (aqui) — se também confirmou
    # querer efetivar a troca, quem processa isso com segurança é o order_agent (única escrita do sistema).
    wants_to_act = products and any(term in normalize(message) for term in ("troca", "trocar", "reembolso", "reembolsar", "estornar"))
    if wants_to_act:
        return nucleo.AgentResult(final_response, event, "order_agent", "cliente confirmou que quer efetivar a troca do produto recomendado", extra_events=events[1:])
    return nucleo.AgentResult(final_response, event, extra_events=events[1:])
