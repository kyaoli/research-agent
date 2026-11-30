"""Public endpoints for attempt history, report downloads and usage estimates."""

import asyncio
from datetime import datetime
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter
from pydantic import StringConstraints
from starlette.responses import RedirectResponse, Response

from research_core.report_review import review_report

from .model_costs import model_pricing, summarize_usage
from .pdf_preview import inspect_pdf
from .report_exports import render_docx, render_pdf
from .task_store import TaskError


TaskID = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]
EvidenceID = Annotated[str, StringConstraints(min_length=1, max_length=128)]
PRIVATE_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def report_router(store, library, config, mutation_lock, require_scope) -> APIRouter:
    router = APIRouter()
    pricing = model_pricing(config.get("RESEARCH_MODEL_PRICING"))

    @router.get("/api/tasks/{task_id}/history")
    def history(task_id: TaskID):
        return {"attempts": store.attempts(task_id)}

    @router.post("/api/tasks/{task_id}/regenerate", status_code=202)
    async def regenerate(task_id: TaskID):
        async with mutation_lock:
            task = await asyncio.to_thread(store.get_task, task_id)
            if task.get("mode") != "research":
                raise TaskError("CONFLICT", "只有已保存报告的研究可以重新生成。")
            payload = await asyncio.to_thread(store.task_payload, task_id)
            document_ids = payload.get("frozen_document_ids", payload["document_ids"])
            await asyncio.to_thread(require_scope, task["conversation_id"], document_ids)
            return await asyncio.to_thread(store.retry, task_id, regenerate=True)

    @router.get("/api/tasks/{task_id}/usage")
    def usage(task_id: TaskID):
        task = store.get_task(task_id)
        events = store.trace(task_id)
        summary = summarize_usage(events, pricing)
        terminal = next((event for event in reversed(events)
                         if event["type"] in {"completed", "failed", "cancelled", "interrupted"}), None)
        summary["elapsed_ms"] = None
        if terminal is not None:
            start = datetime.fromisoformat(task["created_at"])
            finish = datetime.fromisoformat(terminal["created_at"])
            summary["elapsed_ms"] = max(0, round((finish - start).total_seconds() * 1000))
        return summary

    def published_report(task_id: str):
        task = store.get_task(task_id)
        report = (task["result"] or {}).get("report")
        if task.get("mode") != "research" or report is None:
            raise TaskError("NOT_FOUND", "此尝试尚无已提交的报告。")
        return report

    @router.get("/api/tasks/{task_id}/report-review")
    def review(task_id: TaskID):
        return {"rows": review_report(published_report(task_id))}

    def download(task_id: str, extension: str, render, media_type: str):
        return Response(render(published_report(task_id)), media_type=media_type, headers={
            **PRIVATE_HEADERS, "Content-Disposition": f'attachment; filename="research-{task_id}.{extension}"',
        })

    @router.get("/api/tasks/{task_id}/report.pdf")
    def pdf(task_id: TaskID):
        return download(task_id, "pdf", render_pdf, "application/pdf")

    @router.get("/api/tasks/{task_id}/report.docx")
    def docx(task_id: TaskID):
        return download(
            task_id, "docx", render_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    @router.get("/api/evidence/{evidence_id}/highlight")
    def highlight(evidence_id: EvidenceID):
        item = library.get_evidence(evidence_id)
        document = library.get_document(item.document_id)
        path = library.document_file(document.id)
        if document.format != "pdf":
            raise TaskError("NOT_FOUND", "此证据没有 PDF 原文。")
        preview = inspect_pdf(path, item.locators, render=True)
        headers = {**PRIVATE_HEADERS, "X-Frame-Options": "SAMEORIGIN", "X-Preview-Status": preview.status}
        if preview.pdf is None:
            fragment = f"#page={preview.page}" if preview.page else ""
            return RedirectResponse(f"/api/documents/{document.id}/file{fragment}", headers=headers)
        filename = quote(document.filename, safe="")
        return Response(preview.pdf, media_type="application/pdf", headers={
            **headers, "Content-Disposition": f"inline; filename*=UTF-8''{filename}",
        })

    return router
