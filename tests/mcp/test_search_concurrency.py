import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from apps.mcp.service import ResearchService
from research_core import LibrarySearchResult


def test_client_cancellation_keeps_cpu_search_permit_until_worker_exits():
    entered = Event()
    release = Event()
    calls = []

    class SlowLibrary:
        def require_knowledge_base(self, kb, owner_id):
            assert (kb, owner_id) == ("allowed", "reader")

        def search(self, kb, query, document_ids, limit, *, authorized_document_ids, owner_id):
            assert owner_id == "reader"
            calls.append(query)
            entered.set()
            assert release.wait(5)
            return LibrarySearchResult(query=query, results=[], truncated=False, degraded=False)

    async def exercise():
        service = ResearchService(SlowLibrary(), {"allowed": []}, owner_id="reader")

        async def search(query):
            return await service.call("search_documents", {"knowledge_base_id": "allowed", "query": query}, owner="one")

        # Use two threads so a second call can run while the first worker is blocked.
        executor = ThreadPoolExecutor(max_workers=2)
        loop = asyncio.get_running_loop()
        loop.set_default_executor(executor)
        pending = asyncio.create_task(search("first"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            denied = await search("second")
            assert denied["error"]["code"] == "RATE_LIMITED" and denied["error"]["retryable"]
            assert calls == ["first"]
        finally:
            release.set()
            # Join the cancelled call's worker before checking that its permit is reusable.
            executor.shutdown(wait=True)
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        assert (await search("third"))["status"] == "empty"
        assert calls == ["first", "third"]

    asyncio.run(exercise())
