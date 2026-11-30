from pathlib import Path

import pymupdf
import pytest

from research_core import parse_document
from research_core.documents import parse_snapshot


SAMPLES = Path(__file__).resolve().parents[1] / "fixtures" / "documents"


def test_docx_citation_uses_section_and_reading_order_paragraph():
    evidence = parse_document(SAMPLES / "battery-environment.docx", document_id="experiment")
    temperature, method = evidence
    assert temperature.text == "本次电池试验的环境温度为 23 摄氏度。"
    assert temperature.retrieval_text == "电池试验环境\n温度条件\n" + temperature.text
    assert [location.model_dump(exclude_none=True) for location in temperature.locators] == [
        {"section": "电池试验环境 / 温度条件", "paragraph": 3}
    ]
    assert [location.model_dump(exclude_none=True) for location in method.locators] == [
        {"section": "电池试验环境 / 试验方法", "paragraph": 5}
    ]
    assert temperature.snapshot_id == method.snapshot_id
    assert temperature.evidence_id != method.evidence_id


def test_fixtures_cover_text_and_image_only_pdf():
    with pymupdf.open(SAMPLES / "battery-text.pdf") as text_pdf:
        assert "12" in text_pdf[1].get_text()
    with pymupdf.open(SAMPLES / "battery-scan.pdf") as image_pdf:
        assert not image_pdf[0].get_text().strip()
        assert image_pdf[0].get_images()


def test_default_budget_preserves_the_population_of_a_reported_rate(tmp_path):
    heading = "Survey of recurring participation / Findings within the monitored cohorts"
    first = "The first survey covered both residents and visitors and tracked participation across districts, including previously unobserved areas."
    rate = "The survey team found that despite difficulty reaching new residents, the reported participation rate was 37.5% of everyone registered in both cohorts."
    last = "The investigators subsequently visited the same districts to understand why residents and visitors reported different patterns of participation."
    paragraph = " ".join([first, rate, last])
    source = tmp_path / "survey.md"
    source.write_text(f"# {heading}\n\n{paragraph}", encoding="utf-8")
    parsed = parse_snapshot(source, document_id="survey")
    records = [e for e in parsed.evidence if e.locators[0].paragraph == 2]
    assert any(rate in e.text for e in records)
    assert " ".join(e.text for e in records) == paragraph
    assert all(e.retrieval_text.endswith(e.text) and len(e.retrieval_text) <= 360 for e in records)
    first_prefix = records[0].retrieval_text.removesuffix(records[0].text).rstrip()
    assert first_prefix and len(first_prefix) < len(heading) and heading.startswith(first_prefix)
    assert records[-1].retrieval_text.startswith(heading + "\n")
    assert all(e.locators[0].section == heading for e in records)


def test_a_full_budget_sentence_keeps_its_heading_in_the_locator(tmp_path):
    sentence = "样" * 359 + "。"
    source = tmp_path / "record.md"
    source.write_text("# 样本记录\n\n" + sentence + "补充记录。", encoding="utf-8")
    parsed = parse_snapshot(source, document_id="记录")
    body, tail = [e for e in parsed.evidence if e.locators[0].paragraph == 2]
    assert body.text == body.retrieval_text == sentence
    assert body.locators[0].section == tail.locators[0].section == "样本记录"
    assert tail.retrieval_text == "样本记录\n补充记录。"


@pytest.mark.parametrize("cut_after", ["Dr.", "A.", "3.", "e.g.", "U.S.", "Fig."])
def test_scientific_abbreviations_initials_and_decimals_do_not_end_a_sentence(tmp_path, cut_after):
    preface = "The observers repeated the comparison several times to check unusual measurements."
    sentence = "Dr. A. Lee measured 3.14 units, e.g. in the U.S. group (see Fig. 2)."
    text = preface + " " + sentence
    limit = len(preface) + 1 + sentence.index(cut_after) + len(cut_after)
    source = tmp_path / "measurement.txt"
    source.write_text(text)
    records = parse_snapshot(source, document_id="measurement", chunk_size=limit).evidence
    assert [e.text for e in records] == [preface, sentence]


def test_unspaced_chinese_sentences_keep_their_closing_quotes(tmp_path):
    sentences = ["调查员先清点存档里的样本。", "实验记录写道“共有十二组样本合格。”", "第二天又重新核对了一遍。"]
    source = tmp_path / "记录.txt"
    source.write_text("".join(sentences), encoding="utf-8")
    records = parse_snapshot(source, document_id="记录", chunk_size=22).evidence
    assert [e.text for e in records] == sentences
    assert all(e.locators[0].paragraph == 1 for e in records)


@pytest.mark.parametrize(("text", "joiner"), [("group " * 28 + "finished", " "), ("测" * 71, ""), ("A" * 71, "")])
def test_oversized_sentence_still_obeys_the_budget(tmp_path, text, joiner):
    source = tmp_path / "oversize.txt"
    source.write_text(text, encoding="utf-8")
    records = parse_snapshot(source, document_id="oversize", chunk_size=18).evidence
    assert all(0 < len(e.retrieval_text) <= 18 for e in records)
    assert joiner.join(e.text for e in records) == text
