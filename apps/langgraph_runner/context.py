"""Bound the research context independently of provider tokenization."""

from apps.api.task_store import encode

# Each tier retains every evidence identity, including its original label.
TIERS = ((900, True), (480, True), (480, False), (240, False), (120, False), (60, False), (24, False))
CONTEXT_BYTES = 74 * 1024


def encoded_size(value) -> int:
    return len(encode(value).encode("utf-8"))


def compact_context(question, state, *, restored=False):
    evidence = list(state["evidence"].values())
    base = {"question": question, "notebook": state["notebook"], "tool_errors": state["errors"]}
    if restored:
        base["restored_checkpoint"] = True
    leads = {}
    if not state["final_round"]:
        leads = {
            "recent_tools": state["recent_tools"],
            "web_leads": [
                {"candidate_id": item["candidate_id"], "title": item.get("title", "")[:120]}
                for item in list(state["candidates"].values())[-12:]
            ],
        }
    for tier, (chars, details) in enumerate(TIERS, start=1):
        excerpts = []
        for item in evidence:
            row = {key: item[key] for key in ("evidence_id", "label", "source_kind") if key in item}
            if details:
                row.update({key: item[key] for key in ("source_id", "snapshot_id", "fetched_at") if key in item})
                row["title"] = (item.get("title") or "")[:120]
                if item.get("url") and len(item["url"]) <= 300:
                    row["url"] = item["url"]
            excerpts.append({**row, "text": item["text"][:chars]})
        compact = {**base, **(leads if details else {}), "evidence": excerpts}
        content = encode(compact)
        # Include JSON escaping of the whole message in the byte budget.
        if encoded_size(content) <= CONTEXT_BYTES:
            return content, tier
    if state["notebook"]:
        book = state["notebook"]
        compact.update(notebook_truncated=True, notebook={
            "version": book["version"], "notes": [
                {key: note[key] for key in ("subquestion", "evidence_ids", "citations") if key in note}
                for note in book["notes"]
            ],
        })
        content = encode(compact)
        if encoded_size(content) <= CONTEXT_BYTES:
            return content, len(TIERS)
    raise ValueError("Research context exceeds the input limit.")
