"""Change only the registry model pair; dry-run by default, never reset demo data."""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import get_settings
from app.database import DataStore
from scripts.isolation import guard


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--primary', default='claude-sonnet-5-5')
    parser.add_argument('--fallback', default='gpt-6.2-sol')
    args = parser.parse_args()
    if args.primary == args.fallback:
        raise SystemExit('Primary and fallback must be different models')
    if not args.primary.startswith('claude-') or not args.fallback.startswith('gpt-'):
        raise SystemExit('Configure a Claude primary and a GPT fallback')
    settings = get_settings()
    if settings.use_memory_store:
        raise SystemExit('Live model config requires Atlas')
    if args.apply:
        guard(settings, what='configure model fallback')
    store = DataStore(settings)
    await store.connect()
    try:
        collection = store._collection('agent_registry', brain=True)
        count = await collection.count_documents({'active': True})
        if not count:
            raise SystemExit('No active agents; nothing changed')
        print(f'{settings.mongodb_brain_db}: {count} active agents -> {args.primary} / {args.fallback}')
        if args.apply:
            result = await collection.update_many({'active': True}, {'$set': {
                'model': args.primary, 'fallback_model': args.fallback}})
            print(f'Updated {result.modified_count} agents; all other fields preserved')
    finally:
        await store.close()


if __name__ == '__main__':
    asyncio.run(main())
