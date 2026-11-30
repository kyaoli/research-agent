from research_core.report_review import review_report
from research_core.research import partial_report


def test_b08_official_comparison_preserves_the_historical_1128_transcription():
    # From the published b08 task a5ceb210b3f24a74b5020e15d719d6f2.
    paragraph = (
        "**官方侧。** 中文指南的参数表将 `query` 标为 string、必填，说明为“搜索词，1～128 个 Unicode 字符，不能全为空白” [E3]。"
        "英文 API 参考对 schema 的描述一致：“Must contain 1 to 128 Unicode characters and cannot be all whitespace” [E13]；"
        "对应 schema 条目列出 `minLength: 1` 与 `maxLength: 128` [E9] [E6]。两侧原文相互印证，1128 的上限并非单页笔误。"
    )
    report = {"markdown": "# 核对\n## 逐项分析\n" + paragraph, "citations": [
        {"label": "E3", "text": "搜索词，1～128 个 Unicode 字符，不能全为空白"},
        {"label": "E13", "text": "Must contain 1 to 128 Unicode characters and cannot be all whitespace."},
        {"label": "E9", "text": "- `minLength`: `1`"}, {"label": "E6", "text": "- `maxLength`: `128`"},
    ]}
    assert review_report(report) == [{
        "section": "逐项分析", "text": paragraph, "labels": ["E3", "E13", "E9", "E6"], "missing_numbers": ["1128"],
    }]


def test_only_the_current_paragraphs_cited_text_can_match_numbers():
    markdown = (
        "# 报告 0\n\n## 研究问题与范围\n搜索了 50 项 [E2]。\n\n"
        "## 主要发现\n- 上限 128 [E1]。\n- 上限 128 [E2][E1][E2]。\n"
        "  这是上一行的续行。\n\n## 逐项分析\n另一项观察 [E404]。\n"
        "## 冲突与不确定性\n缺少数据，估计 222。\n\n## 结论\n9 或 19，见 [E1]。\n"
        "## 引用来源\n- [E1] 页码 34\n- [E2] 页码 50"
    )
    rows = review_report({"markdown": markdown, "citations": [
        {"label": "E1", "text": "记录为 1128 和 19。"}, {"label": "E2", "text": "记录为 128。"},
    ]})
    assert [(row["section"], row["labels"], row["missing_numbers"]) for row in rows] == [
        ("主要发现", ["E1"], ["128"]), ("主要发现", ["E2", "E1"], []), ("逐项分析", [], []),
        ("冲突与不确定性", [], []), ("结论", ["E1"], ["9"]),
    ]
    assert rows[1]["text"] == "- 上限 128 [E2][E1][E2]。\n  这是上一行的续行。"


def test_numbers_keep_sign_and_decimals_but_normalize_width_grouping_and_ranges():
    paragraph = (
        "**2. 检查。** PX-4、HTTP/2、v2.7.4、版本 3.8 及 https://example.org/a123/42?rev=8，"
        "测量得到－１，２３４．５、负载 +4.0、温差 -5--2，另见 5.2 与 ５．２ [E76]。"
    )
    rows = review_report({"markdown": "## 逐项分析\n" + paragraph, "citations": [
        {"label": "E76", "text": "三次观测分别为 −1234.5，-5 至 -2；另有 4.0 和 152。"},
    ]})
    assert rows[0]["missing_numbers"] == ["+4.0", "5.2"]
    assert rows[0]["text"] == paragraph


def test_unpublished_content_or_standard_refusal_has_no_review_paragraphs():
    assert review_report({"markdown": "", "citations": []}) == []
    assert review_report(partial_report("缺少可用原文", goal="请求数据")) == []
