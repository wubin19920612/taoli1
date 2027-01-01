"""纯函数 JSON / 文本编解码器（orjson 优先 + NaN/Infinity 兼容回退 + >=128KiB 后台线程卸载）。

安全不变量：
- 后台工作线程仅接触不可变 bytes / str 参数，严禁访问或修改任何 app.state / ORM / 连接对象。
- Pydantic BaseModel 响应请直接调用 model.model_dump_json()（pydantic-core Rust 直出），
  严禁写成 encode_json_bytes(model.model_dump(mode="json")) 造成双重字典分配。
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import orjson

from app.runtime.perf_flags import perf_json_offload_bytes, perf_orjson_enabled


def decode_json_bytes(raw: bytes | bytearray | memoryview | str) -> Any:
    """解码 JSON 载荷；优先走 orjson，遇非标字面量（如 NaN/Infinity）回退标准库 json.loads。"""
    if perf_orjson_enabled():
        payload = bytes(raw) if isinstance(raw, memoryview) else raw
        try:
            return orjson.loads(payload)
        except orjson.JSONDecodeError:
            # 回退标准库以兼容上游偶发 NaN / Infinity 非标 JSON 字面量，并保持抛出标准 JSONDecodeError(ValueError)
            if isinstance(payload, (bytes, bytearray)):
                return json.loads(payload.decode("utf-8", errors="strict"))
            return json.loads(payload)
    if isinstance(raw, memoryview):
        return json.loads(bytes(raw).decode("utf-8", errors="strict"))
    if isinstance(raw, (bytes, bytearray)):
        return json.loads(raw.decode("utf-8", errors="strict"))
    return json.loads(raw)


async def decode_json_bytes_async(raw: bytes | bytearray | str) -> Any:
    """异步解码 JSON：当载荷体积 >= TAOLI_PERF_JSON_OFFLOAD_BYTES（默认 128 KiB）时卸载至后台线程。"""
    threshold = perf_json_offload_bytes()
    if len(raw) >= threshold:
        immutable_raw = bytes(raw) if isinstance(raw, bytearray) else raw
        return await asyncio.to_thread(decode_json_bytes, immutable_raw)
    return decode_json_bytes(raw)


async def decode_response_json_async(response: Any) -> Any:
    """从 httpx.Response 解码 JSON；自动兼容单测无 bytes .content 的轻量桩对象。"""
    raw = getattr(response, "content", None)
    if isinstance(raw, (bytes, bytearray)):
        return await decode_json_bytes_async(raw)
    return response.json()


def decode_text_bytes(raw: bytes, encoding: str = "utf-8") -> str:
    try:
        return raw.decode(encoding, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


async def decode_response_text_async(response: Any) -> str:
    """从 httpx.Response 解码文本；大体积 HTML/文本（>=128 KiB）卸载至工作线程解码。"""
    raw = getattr(response, "content", None)
    if isinstance(raw, (bytes, bytearray)) and len(raw) >= perf_json_offload_bytes():
        enc = getattr(response, "encoding", None) or "utf-8"
        immutable_raw = bytes(raw) if isinstance(raw, bytearray) else raw
        return await asyncio.to_thread(decode_text_bytes, immutable_raw, str(enc))
    return response.text


def _default_fallback(obj: Any) -> Any:
    if isinstance(obj, (set, frozenset)):
        return list(obj)
    isoformat = getattr(obj, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        return model_dump(mode="json")
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def encode_json_bytes(
    payload: Any,
    *,
    default: Callable[[Any], Any] | None = None,
) -> bytes:
    """将原生 dict/list 序列化为 UTF-8 JSON bytes（优先 orjson，异常或关闭开关时回退标准库）。"""
    eff_default = default or _default_fallback
    if perf_orjson_enabled():
        try:
            return orjson.dumps(
                payload,
                default=eff_default,
                option=orjson.OPT_NON_STR_KEYS,
            )
        except (TypeError, ValueError, orjson.JSONEncodeError):
            pass
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        default=eff_default,
    ).encode("utf-8")
