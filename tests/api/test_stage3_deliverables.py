import asyncio
from io import BytesIO

import httpx
import pymupdf
import pytest
from docling_parse.pdf_parser import DoclingPdfParser
from docx import Document

from apps.api.model_costs import call_estimate, model_pricing
from apps.api.pdf_preview import inspect_pdf
from apps.api.report_exports import render_pdf
from apps.api.stage1 import create_stage1_app
from research_core import Library
from research_core.contracts import BoundingBox, Locator


PRICE = '{"deepseek-flash":{"currency":"CNY","input_per_million":3,"output_per_million":6,"cache_read_per_million":0.3}}'


def test_research_versions_download_and_usage(tmp_path):
    library = Library(tmp_path, qdrant_url="http://unused.invalid")
    kb = library.create_knowledge_base("版本测试")
    app = create_stage1_app(
        library, serve_web=False, start_workers=False, env={"RESEARCH_MODEL_PRICING": PRICE},
    )
    store = app.state.task_store
    conversation = store.create_conversation(kb.id)
    cid = conversation["id"]
    task = store.enqueue_question(cid, "研究问题", [], request_key="study", options={"mode": "research"})
    other = store.enqueue_question(cid, "无关问题", [], request_key="other", options={"mode": "research"})
    tid = task["id"]

    store.claim("answer")
    store.record(tid, "model.started", {"model": "deepseek-flash", "attempt": 1})
    store.record(tid, "model.completed", {
        "model": "deepseek-flash", "attempt": 1, "status": "ok", "elapsed_ms": 735,
        "usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 1_150, "cache_read_tokens": 1_000},
    })
    report = {
        "completion": "complete", "markdown": "# 研究报告\n## 主要发现\n试验结论见 [E1]。",
        "citations": [{
            "label": "E1", "title": "电池试验", "filename": "试验报告.pdf", "evidence_id": "ev:e1",
            "snapshot_id": "snapshot:e1", "locators": [{"page_number": 2, "section": "表格说明"}],
        }],
    }
    store.finish(tid, "succeeded", result={"report": report, "answer": report["markdown"], "citations": report["citations"]})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            assert (await client.get(f"/api/tasks/{other['id']}/report.pdf")).status_code == 404
            pdf_url = f"/api/tasks/{tid}/report.pdf"
            pdf_response = await client.get(pdf_url)
            assert pdf_response.status_code == 200
            with pymupdf.open(stream=pdf_response.content, filetype="pdf") as pdf:
                pdf_text = "".join(page.get_text() for page in pdf)
            docx = await client.get(f"/api/tasks/{tid}/report.docx")
            docx_text = "\n".join(para.text for para in Document(BytesIO(docx.content)).paragraphs)
            for text in (pdf_text, docx_text):
                assert all(x in text for x in ("试验结论", "[E1]", "试验报告.pdf", "第 2 页", "表格说明"))
            usage = (await client.get(f"/api/tasks/{tid}/usage")).json()
            assert usage["calls"][0]["elapsed_ms"] == 735
            assert usage["calls"][0]["estimate"]["amount"] == pytest.approx(0.0009)
            assert usage["estimate"] == usage["calls"][0]["estimate"]

            regen = f"/api/tasks/{tid}/regenerate"
            responses = await asyncio.gather(client.post(regen), client.post(regen))
            assert [r.status_code for r in responses] == [202, 202]
            assert responses[0].json()["id"] == responses[1].json()["id"]
            next_id = responses[0].json()["id"]
            assert (await client.get(f"/api/tasks/{next_id}/report.pdf")).status_code == 404
            history = (await client.get(f"/api/tasks/{next_id}/history")).json()["attempts"]
            assert [attempt["id"] for attempt in history] == [tid, next_id]
            assert history[0]["result"]["report"] == report
            assert history[1]["result"] is None

    asyncio.run(scenario())


@pytest.mark.parametrize("origin", ["TOPLEFT", "BOTTOMLEFT"])
@pytest.mark.parametrize("user_unit", [1, 2])
def test_pdf_preview_aligns_docling_coords_on_cropped_rotated_page(tmp_path, origin, user_unit):
    path = tmp_path / "original.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=300)
        page.insert_text((95, 120), "Exact cited words", fontsize=15)
        page.insert_text((95, 160), "Unrelated words", fontsize=15)
        page.set_cropbox(pymupdf.Rect(40, 30, 380, 240))
        page.set_rotation(90)
        doc.xref_set_key(page.xref, "UserUnit", str(user_unit))
        doc.save(path)
    original = path.read_bytes()
    with pymupdf.open(path) as original_doc:
        blocks = original_doc[0].get_text("blocks")
        expected = pymupdf.Rect(blocks[0][:4])
        unrelated = pymupdf.Rect(blocks[1][:4])
    parsed = DoclingPdfParser().load(path)
    for _, segment in parsed.iterate_pages():
        box = segment.textline_cells[0].rect.to_bounding_box()
        if origin == "TOPLEFT":
            box = box.to_top_left_origin(segment.dimension.height)
        locator = Locator(
            page_number=1, bbox=BoundingBox(l=box.l, t=box.t, r=box.r, b=box.b), coord_origin=origin,
        )
        break
    preview = inspect_pdf(path, [locator], render=True)
    assert preview.status == "highlight" and preview.page == 1
    with pymupdf.open(stream=preview.pdf, filetype="pdf") as preview_doc:
        page = preview_doc[0]
        assert page.rotation == 90
        # PyMuPDF reports exported QuadPoints in different coordinates for a
        # rotated page with /UserUnit. Compare in the unrotated viewing frame.
        page.set_rotation(0)
        annotations = list(page.annots())
        assert len(annotations) == 1 and annotations[0].type[1] == "Highlight"
        vertices = annotations[0].vertices
        bounds = pymupdf.Rect(vertices[0], vertices[3])
        assert bounds.intersects(expected)
        assert not bounds.intersects(unrelated)
        assert bounds.width >= expected.width - 1
    assert path.read_bytes() == original
    assert inspect_pdf(path, [Locator(page_number=1)], render=True).status == "page"
    assert inspect_pdf(path, [Locator(page_number=999)], render=True).status == "document"


def test_missing_or_inconsistent_usage_and_prices_remain_unestimated():
    pricing = model_pricing(PRICE)
    observed = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 30, "cache_read_tokens": 15}
    assert call_estimate("different-model", observed, pricing)["amount"] is None
    assert call_estimate("deepseek-flash", None, pricing)["amount"] is None
    assert call_estimate("deepseek-flash", {**observed, "cache_read_tokens": 30}, pricing)["amount"] is None
    assert call_estimate("deepseek-flash", {**observed, "cache_read_tokens": None}, pricing)["amount"] is None
    assert call_estimate("deepseek-flash", {**observed, "cache_write_tokens": 1}, pricing)["amount"] is None
    estimated = call_estimate("deepseek-flash", observed, pricing)
    assert estimated == {"amount": 0.0000645, "currency": "CNY", "reason": None}


def test_pdf_export_preserves_long_source_url():
    url = "https://example.org/" + "z" * 1_200 + "?key=value&other=2"
    report = {"markdown": "# 研究报告", "citations": [{
        "label": "E1", "title": "网页来源", "url": url, "evidence_id": "web:e1", "snapshot_id": "snapshot:e1",
    }]}
    with pymupdf.open(stream=render_pdf(report), filetype="pdf") as pdf:
        assert sum(page.get_text().count("z") for page in pdf) == 1_200
        assert any(link.get("uri") == url for page in pdf for link in page.get_links())
