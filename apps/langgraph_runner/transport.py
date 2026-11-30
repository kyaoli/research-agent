"""Bounded OpenAI-compatible streaming transport and authenticated capability bridge."""

import json
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx


class RunError(Exception):
    def __init__(self, code, message, status=None):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class ModelConfig:
    model: str
    provider: str
    base_url: str
    key: str = field(repr=False)

    @classmethod
    def from_env(cls, mode):
        provider = os.environ.get("RESEARCH_MODEL_PROVIDER") or ("cpa" if mode == "qa" else "deepseek")
        if provider not in {"deepseek", "cpa"}:
            raise ValueError("Unknown provider")
        prefix = provider.upper()
        deepseek = provider == "deepseek"
        model = os.environ.get("RESEARCH_MODEL") or ("deepseek-flash" if deepseek else "gpt-6-luna")
        url = os.environ.get(prefix + "_BASE_URL") or ("https://api.deepseek.com" if deepseek else "")
        key = os.environ.get(prefix + "_API_KEY", "").strip()
        permitted = {"deepseek-flash", "deepseek-v4-pro"} if deepseek else {"gpt-6-luna", "gpt-6.1-sol", "gpt-6.1-terra", "gemini-3.8-flash"}
        if not key or model not in permitted:
            raise ValueError("Missing or invalid model configuration")
        validate_url(url)
        return cls(model, provider, url.rstrip("/"), key)


def validate_url(url):
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ValueError("Invalid service URL")
    return parts


def usage_counts(usage):
    if not isinstance(usage, dict):
        return None
    def count(value):
        return value if type(value) is int and value >= 0 else None
    prompt = count(usage.get("prompt_tokens"))
    cached = count(usage.get("prompt_cache_hit_tokens"))
    if cached is None:
        cached = count((usage.get("prompt_tokens_details") or {}).get("cached_tokens"))
    return {"input_tokens": prompt - (cached or 0) if prompt is not None and prompt >= (cached or 0) else None,
            "output_tokens": count(usage.get("completion_tokens")), "total_tokens": count(usage.get("total_tokens")),
            "cache_read_tokens": cached, "cache_write_tokens": None}


async def stream_lines(response):
    """Frame SSE lines before UTF-8 decoding. Bound even comments and unterminated lines."""
    pending = bytearray()
    received = 0
    async for chunk in response.aiter_bytes():
        received += len(chunk)
        if received > 2_000_000:
            raise RunError("MODEL_OUTPUT_LIMIT", "Model stream exceeded its size limit.", response.status_code)
        start = 0
        while start < len(chunk):
            newline = chunk.find(b"\n", start)
            end = len(chunk) if newline < 0 else newline
            if len(pending) + end - start > 128 * 1024:
                raise RunError("MODEL_OUTPUT_LIMIT", "Model stream line exceeded its size limit.", response.status_code)
            pending.extend(chunk[start:end])
            if newline < 0:
                break
            yield pending.rstrip(b"\r").decode("utf-8")
            pending.clear()
            start = newline + 1
    if pending:
        yield pending.rstrip(b"\r").decode("utf-8")


class Transport:
    def __init__(self, config, client, bridge_client, request):
        self.config = config
        self.client = client
        self.bridge_client = bridge_client
        self.request = request

    async def bridge(self, url, arguments=None):
        headers = {"authorization": "Bearer " + self.request["bridge_token"]}
        async with self.bridge_client.stream("POST", url, headers=headers, json=arguments) as response:
            content = bytearray()
            async for chunk in response.aiter_bytes():
                if len(content) + len(chunk) > 32_768:
                    raise ValueError("Tool response too large")
                content.extend(chunk)
            return response.status_code, json.loads(content)

    async def permit(self):
        try:
            status, payload = await self.bridge(self.request["model_permit_url"])
            if status == 200 and payload.get("ok") is True:
                return
            error = payload.get("error")
            if valid_error(error):
                raise RunError(error["code"], error["message"])
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        raise RunError("MODEL_PERMIT_UNAVAILABLE", "The model request could not be authorized.")

    async def invoke(self, name, args):
        from apps.api.agent_tools import tool_error
        try:
            status, data = await self.bridge(self.request["bridge_url"] + name, args)
            if status < 300 and isinstance(data, dict) and valid_observation(name, data):
                return data
            error = data.get("error") if isinstance(data, dict) else None
            if valid_error(error):
                return tool_error(error["code"], error["message"], error.get("retryable", False))
            return tool_error("INVALID_TOOL_RESPONSE", "工具服务返回无效观察。")
        except (httpx.HTTPError, ValueError):
            return tool_error("TOOL_UNAVAILABLE", "无法连接工具服务。", True)

    async def complete(self, payload, on_text):
        headers = {"authorization": "Bearer " + self.config.key}
        try:
            async with self.client.stream("POST", self.config.base_url + "/chat/completions",
                                          headers=headers, json=payload) as response:
                if not response.is_success:
                    raise RunError("MODEL_REQUEST_FAILED", f"Model provider returned HTTP {response.status_code}.", response.status_code)
                calls = {}
                text = []
                finish = None
                usage = None
                async for line in stream_lines(response):
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    chunk = json.loads(data)
                    if chunk.get("error"):
                        raise RunError("MODEL_REQUEST_FAILED", "Model stream reported failure.", response.status_code)
                    if chunk.get("usage"):
                        usage = usage_counts(chunk["usage"])
                    for choice in chunk.get("choices", ()):
                        if choice.get("index", 0) != 0:
                            continue
                        finish = choice.get("finish_reason") or finish
                        delta = choice.get("delta") or {}
                        if delta.get("content"):
                            text.append(delta["content"])
                            on_text(delta["content"])
                        for fragment in delta.get("tool_calls") or ():
                            index = fragment["index"]
                            item = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                            item["id"] += fragment.get("id") or ""
                            function = fragment.get("function") or {}
                            for key in ("name", "arguments"):
                                item["function"][key] += function.get(key) or ""
                if finish not in ("stop", "tool_calls", "length"):
                    raise RunError("MODEL_REQUEST_FAILED", "Model stream did not finish.", response.status_code)
                message = {"role": "assistant", "content": "".join(text)}
                if calls:
                    message["tool_calls"] = [calls[key] for key in sorted(calls)]
                    identifiers = [c["id"] for c in message["tool_calls"]]
                    if len(set(identifiers)) != len(identifiers) or any(not c or len(c) > 256 for c in identifiers):
                        raise RunError("UNEXPECTED_TOOL_CALL", "Model supplied invalid tool call IDs.")
                return message, finish, usage, response.status_code
        except httpx.HTTPError:
            raise RunError("MODEL_TRANSPORT_FAILED", "The connection to the model service failed.") from None
        except (ValueError, IndexError, KeyError, TypeError, AttributeError):
            raise RunError("MODEL_REQUEST_FAILED", "The model service returned an invalid stream.") from None


def valid_error(error):
    return (isinstance(error, dict) and isinstance(error.get("code"), str)
            and re.fullmatch("[A-Z_]{1,50}", error["code"])
            and isinstance(error.get("message"), str) and 0 < len(error["message"]) <= 300
            and isinstance(error.get("retryable", False), bool))


def valid_notebook(book):
    return (isinstance(book, dict) and type(book.get("version")) is int and book["version"] >= 0
            and isinstance(book.get("notes"), list)
            and all(isinstance(note, dict) and isinstance(note.get("subquestion"), str)
                    and isinstance(note.get("evidence_ids"), list)
                    and all(isinstance(item, str) for item in note["evidence_ids"])
                    and all(note.get(key) is None or isinstance(note[key], str) for key in ("finding", "gap", "conflict"))
                    for note in book["notes"]))


def valid_observation(name, data):
    evidence, candidates = data.get("evidence"), data.get("candidates")
    if not (data.get("status") in ("ok", "empty", "partial", "error")
            and isinstance(evidence, list) and len(evidence) <= 8
            and isinstance(candidates, list) and len(candidates) <= 5
            and all(isinstance(data.get(key), bool) for key in ("truncated", "degraded"))
            and all(isinstance(row, dict) and isinstance(row.get("evidence_id"), str)
                    and isinstance(row.get("label"), str) and re.fullmatch(r"E[1-9]\d?", row["label"])
                    and isinstance(row.get("text"), str) for row in evidence)
            and all(isinstance(row, dict) and isinstance(row.get("candidate_id"), str) for row in candidates)):
        return False
    if data["status"] == "error":
        return not evidence and not candidates and valid_error(data.get("error"))
    if data.get("error") is not None:
        return False
    book = data.get("notebook")
    if name in ("update_research_notes", "read_research_notes"):
        return valid_notebook(book) and not evidence and not candidates
    return book is None
