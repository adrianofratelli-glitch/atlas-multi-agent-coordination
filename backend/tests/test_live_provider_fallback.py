"""LIVE=1: real Atlas/GPT tool calling, with faults confined to the Claude client."""
import os
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
from anthropic import APIStatusError, APITimeoutError

if os.getenv('LIVE') == '1':
    os.environ['LANGFUSE_PUBLIC_KEY'] = os.environ['LANGFUSE_SECRET_KEY'] = ''

pytestmark = [pytest.mark.live, pytest.mark.skipif(os.getenv('LIVE') != '1', reason='requires LIVE=1')]


@pytest.mark.parametrize('failure', ['none', '404', '500', 'timeout'])
async def test_full_turn_uses_real_tools_after_provider_failure(monkeypatch, failure):
    from app.database import DataStore
    from app.llm import LLMGateway, _circuits
    from app.orchestration import OrchestrationService
    from scripts.isolation import guard, test_settings

    settings = guard(test_settings(demo_mode=False), what='live provider fallback')
    store = DataStore(settings)
    await store.connect()
    registry = store._collection('agent_registry', brain=True)
    original = await registry.find({'active': True}, {'model': 1, 'fallback_model': 1}).to_list(None)
    llm = LLMGateway(settings)
    key = 'provider-test-' + uuid.uuid4().hex[:12]
    request = httpx.Request('POST', 'https://example.invalid')
    try:
        await registry.update_many({'active': True}, {'$set': {
            'model': 'claude-sonnet-5-5', 'fallback_model': 'gpt-6.2-sol'}})
        await store._collection('orders').insert_one({
            'order_id': 'PED-98765', 'customer_key': key, 'owner_customer_key': key, 'status': 'entregue',
            'product_name': 'Produto de teste', 'total': 100})
        if failure != 'none':
            error = APITimeoutError(request=request) if failure == 'timeout' else APIStatusError(
                'injected provider failure', response=httpx.Response(int(failure), request=request), body=None)
            monkeypatch.setattr(llm.anthropic_client.messages, 'create', AsyncMock(side_effect=error))
        _circuits.clear()
        service = OrchestrationService(store, llm, settings.global_turn_token_budget)
        result = await service.run_turn('Onde está meu pedido PED-98765?',
                                       {'customer_key': key, 'area': 'varejo',
                                        'name': 'Teste', 'plan': 'essencial'}, None)
        assert result.response and 'entregue' in result.response.lower()
        calls = result.model_dump()['llm_calls']
        success = [c for c in calls if c['status'] == 'ok']
        expected = 'claude-sonnet-5-5' if failure == 'none' else 'gpt-6.2-sol'
        assert success and all(c['model'] == expected for c in success)
        if failure != 'none':
            assert all(c['fallback'] and c['protocol'] == 'responses' for c in success)
        assert any(e.op == 'read' and e.collection == 'orders' for e in result.timeline)
        print(f'{failure}: {expected}, real order tools, passed', flush=True)
    finally:
        for doc in original:
            await registry.update_one({'_id': doc['_id']}, {'$set': {
                'model': doc['model'], 'fallback_model': doc.get('fallback_model')}})
        for name in await store.client[settings.mongodb_db].list_collection_names():
            await store._collection(name).delete_many({'customer_key': key})
        prefix = {'thread_id': {'$gte': key + ':', '$lt': key + ';'}}
        for name in ('langgraph_checkpoints', 'langgraph_checkpoint_writes'):
            await store._collection(name).delete_many(prefix)
        await llm.anthropic_client.close()
        await store.close()
