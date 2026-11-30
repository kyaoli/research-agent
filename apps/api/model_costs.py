"""Estimate model-call fees from committed runner observations."""

from datetime import datetime
from decimal import Decimal
import json
import re


CATEGORIES = ("input", "output", "cache_read", "cache_write")


def model_pricing(value: str | None) -> dict:
    try:
        raw = json.loads(value or "{}", parse_float=Decimal)
    except (ValueError, ArithmeticError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result = {}
    for model, settings in raw.items():
        if not isinstance(settings, dict):
            continue
        currency = settings.get("currency")
        if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
            continue
        rates = {}
        for category in CATEGORIES:
            value = settings.get(f"{category}_per_million")
            if type(value) in (int, Decimal) and 0 <= value <= 10**9:
                rates[category] = Decimal(value)
        result[model] = (currency, rates)
    return result


def _estimate(*, amount=None, currency=None, reason=None) -> dict:
    return {"amount": float(amount) if amount is not None else None, "currency": currency, "reason": reason}


def _count(value) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def call_estimate(model: str, usage: dict | None, pricing: dict) -> dict:
    if not isinstance(usage, dict):
        return _estimate(reason="没有完整的模型用量。")
    if model not in pricing:
        return _estimate(reason="未配置该模型的单价。")
    currency, rates = pricing[model]
    counts = {key: _count(usage.get(f"{key}_tokens")) for key in CATEGORIES}
    total = _count(usage.get("total_tokens"))
    if counts["input"] is None or counts["output"] is None or total is None:
        return _estimate(currency=currency, reason="缺少输入、输出或总 token 数。")
    observed = sum(value for value in counts.values() if value is not None)
    unexplained = total - observed
    missing = [key for key, value in counts.items() if value is None]
    if unexplained < 0 or (unexplained and not missing):
        return _estimate(currency=currency, reason="各项 token 数与总量不一致。")
    # Pi separates uncached input from cache-read and cache-write tokens.
    # A zero remainder reconciles zero-sized cache categories. A positive
    # unassigned remainder can be priced only if all possible tiers agree.
    if unexplained:
        unknown_rates = {rates.get(key) for key in missing}
        if None in unknown_rates or len(unknown_rates) != 1:
            return _estimate(currency=currency, reason="缓存用量或对应单价不足。")
        charge = unexplained * unknown_rates.pop()
    else:
        charge = Decimal(0)
    for key, count in counts.items():
        if count:
            if key not in rates:
                return _estimate(currency=currency, reason="缺少有用量的计费项单价。")
            charge += count * rates[key]
    return _estimate(currency=currency, amount=charge / 1_000_000)


def summarize_usage(events: list[dict], pricing: dict) -> dict:
    calls = {}
    for event in events:
        event_type = event["type"]
        if event_type not in {"model.started", "model.completed"}:
            continue
        data = event["data"]
        model, attempt = data.get("model"), data.get("attempt")
        key = (model, attempt)
        if event_type == "model.started":
            calls[key] = {
                "seq": event["seq"], "model": model, "attempt": attempt, "status": "incomplete",
                "elapsed_ms": None, "usage": None, "estimate": _estimate(reason="没有收到调用结束记录。"),
                "started_at": event["created_at"],
            }
        else:
            record = calls.setdefault(key, {"seq": event["seq"], "model": model, "attempt": attempt})
            elapsed_ms = _count(data.get("elapsed_ms"))
            if elapsed_ms is None and record.get("started_at"):
                start = datetime.fromisoformat(record["started_at"])
                end = datetime.fromisoformat(event["created_at"])
                elapsed_ms = max(0, round((end - start).total_seconds() * 1000))
            usage = data.get("usage")
            record.update(
                status=data.get("status"), elapsed_ms=elapsed_ms, usage=usage,
                estimate=call_estimate(model, usage, pricing),
            )
    rows = list(calls.values())
    estimates = [row["estimate"] for row in rows]
    currencies = {item["currency"] for item in estimates}
    if not estimates:
        summary = _estimate(reason="此尝试没有模型调用记录。")
    elif any(item["amount"] is None for item in estimates):
        summary = _estimate(reason="部分调用无法估算，未计算总额。")
    elif len(currencies) != 1:
        summary = _estimate(reason="调用使用不同币种，未合并总额。")
    else:
        summary = _estimate(
            currency=currencies.pop(), amount=sum(Decimal(str(item["amount"])) for item in estimates),
        )
    return {
        "calls": rows, "estimate": summary,
        "basis": "按配置单价估算的模型费用，不含联网搜索、抓取或峰谷动态计费，不是账单。",
    }
