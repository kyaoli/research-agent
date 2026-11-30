import asyncio
import sqlite3

import httpx

from apps.api.stage1 import create_stage1_app
from research_core import Library


def test_report_review_reads_only_the_requested_published_attempt(tmp_path):
    library = Library(tmp_path, qdrant_url="http://unused.invalid")
    kb = library.create_knowledge_base("核对测试")
    app = create_stage1_app(library, serve_web=False, start_workers=False, env={})
    store = app.state.task_store
    conversation_id = store.create_conversation(kb.id)["id"]
    first = store.enqueue_question(conversation_id, "上限？", [], request_key="first", options={"mode": "research"})["id"]

    def publish(task_id, value):
        paragraph = f"记录上限为 {value} [E1]。"
        report = {"markdown": "# 记录\n## 结论\n" + paragraph, "completion": "complete",
                  "citations": [{"label": "E1", "text": "记录上限为 128。"}]}
        store.finish(task_id, "succeeded", result={"report": report, "answer": report["markdown"], "citations": report["citations"]})

    publish(first, "1128")
    second = store.retry(first, regenerate=True)["id"]
    publish(second, "128")
    pending = store.retry(second, regenerate=True)["id"]
    fixed = store.enqueue_question(conversation_id, "普通问答", [], request_key="fixed")["id"]
    store.finish(fixed, "succeeded", result={"answer": "128", "citations": []})

    async def get_reviews():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            for task_id in (pending, fixed, "unknown"):
                assert (await client.get(f"/api/tasks/{task_id}/report-review")).status_code == 404
            for task_id, number, missing in [(first, "1128", ["1128"]), (second, "128", []), (first, "1128", ["1128"])]:
                response = await client.get(f"/api/tasks/{task_id}/report-review")
                assert response.status_code == 200
                assert response.json() == {"rows": [{"section": "结论", "text": f"记录上限为 {number} [E1]。",
                                                     "labels": ["E1"], "missing_numbers": missing}]}

    # A long-lived observer sees data_version advance for writes on any other connection.
    with sqlite3.connect(store.path) as observer:
        before = observer.execute("PRAGMA data_version").fetchone()
        traces = {task_id: store.trace(task_id) for task_id in (first, second, pending, fixed)}
        asyncio.run(get_reviews())
        assert observer.execute("PRAGMA data_version").fetchone() == before
        assert {task_id: store.trace(task_id) for task_id in traces} == traces
