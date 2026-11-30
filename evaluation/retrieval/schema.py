"""Validate the prepared passage corpus and its scoped relevance judgments."""


def validate_dataset(dataset):
    passage_scope = {}
    for p in dataset["passages"]:
        if not all(isinstance(p.get(key), str) and p[key].strip() for key in ("scope", "id", "text")):
            raise ValueError("each passage needs a scope, id and text")
        if p["id"] in passage_scope or not isinstance(p.get("title"), str):
            raise ValueError(f"duplicate ID or missing title: {p['id']}")
        passage_scope[p["id"]] = p["scope"]
    scopes = set(passage_scope.values())
    ids = set()
    for q in dataset["queries"]:
        if not all(isinstance(q.get(key), str) and q[key].strip() for key in ("id", "query", "dataset", "language")):
            raise ValueError("each query needs an id, query, dataset and language")
        if q["id"] in ids or q.get("scope") not in scopes:
            raise ValueError(f"duplicate query or unknown scope: {q['id']}")
        ids.add(q["id"])
        gold = q.get("relevant")
        if not isinstance(gold, list) or len(set(gold)) != len(gold):
            raise ValueError(f"missing or duplicate relevance judgments: {q['id']}")
        if q.get("kind") != ("answerable" if gold else "unanswerable"):
            raise ValueError(f"inconsistent query kind: {q['id']}")
        if any(passage_scope.get(pid) != q["scope"] for pid in gold):
            raise ValueError(f"missing or out-of-scope gold passage: {q['id']}")
    if not ids or not scopes:
        raise ValueError("empty evaluation dataset")
