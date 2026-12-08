"""OpenAI 兼容协议适配器：DeepSeek 官方、中转站、智谱等均可用。"""
from __future__ import annotations

import json
import time

import requests

from litagent.config import Settings
from litagent.llm.base import LLMClient, LLMError, LLMResponse

# 可重试的状态码：限流与服务端错误
RETRY_STATUS = {429, 500, 502, 503, 504}

# 回传模型时保留的字段。DeepSeek 系列会返回 reasoning_content，属于响应侧
# 内容，原样回传会触发 400，因此统一做白名单过滤。
ALLOWED_MESSAGE_KEYS = ("role", "content", "tool_calls", "name", "tool_call_id")


class OpenAICompatClient(LLMClient):
    supports_streaming = True

    def __init__(self, settings: Settings):
        self.settings = settings

    def chat(self, messages, tools=None, on_delta=None) -> LLMResponse:
        base_payload = {
            "model": self.settings.model,
            "messages": messages,
            "temperature": self.settings.temperature,
        }
        if tools:
            base_payload["tools"] = tools
            base_payload["tool_choice"] = "auto"

        stream = on_delta is not None
        headers = {
            "Authorization": "Bearer {}".format(self.settings.api_key),
            "Content-Type": "application/json",
            "User-Agent": "litagent/0.1",
        }

        last_error = None
        fallback_plain = False
        stream_options_ok = True
        for attempt in range(self.settings.max_retries + 1):
            use_stream = stream and not fallback_plain
            payload = dict(base_payload)
            if use_stream:
                payload["stream"] = True
                if stream_options_ok:
                    payload["stream_options"] = {"include_usage": True}

            emitted = [False]

            def emit(piece):
                emitted[0] = True
                on_delta(piece)

            try:
                response = requests.post(
                    self.settings.chat_url,
                    headers=headers,
                    json=payload,
                    timeout=self.settings.timeout,
                    stream=use_stream,
                )
            except requests.RequestException as exc:
                last_error = exc
                if use_stream and not emitted[0]:
                    # 流式连接被重置：改走普通请求，绕开对 SSE 不友好的网络设备
                    fallback_plain = True
            else:
                if response.status_code == 200:
                    if not use_stream:
                        return self._parse(response)
                    try:
                        return self._parse_stream(response, emit)
                    except requests.RequestException as exc:
                        last_error = exc
                        if not emitted[0]:
                            fallback_plain = True
                    except (ValueError, LLMError) as exc:
                        last_error = exc
                    finally:
                        response.close()
                    if emitted[0]:
                        raise LLMError("流式输出中断: {}".format(last_error))
                elif (
                    response.status_code == 400
                    and use_stream
                    and stream_options_ok
                    and "stream_options" in response.text.lower()
                ):
                    # 部分兼容实现不认识 stream_options，去掉后重发
                    stream_options_ok = False
                    last_error = LLMError("API 调用失败: 400, {}".format(response.text))
                    response.close()
                    continue
                elif response.status_code not in RETRY_STATUS:
                    body = response.text
                    response.close()
                    raise LLMError(
                        "API 调用失败: {}, {}".format(response.status_code, body)
                    )
                else:
                    last_error = LLMError(
                        "API 调用失败: {}, {}".format(response.status_code, response.text)
                    )
                    response.close()

            if attempt < self.settings.max_retries:
                time.sleep(2 ** attempt)

        raise LLMError(
            "重试 {} 次后仍失败（base={}, model={}）: {}".format(
                self.settings.max_retries,
                self.settings.base_url,
                self.settings.model,
                last_error,
            )
        )

    @staticmethod
    def _parse_stream(response, on_delta):
        """解析 SSE 流：正文增量回调，工具调用分片聚合。"""
        content_parts = []
        calls = {}
        usage = {}
        model = ""
        for raw in response.iter_lines(decode_unicode=False):
            if not raw:
                continue
            # 不依赖响应头里的 charset：不少中转站的 SSE 不带 charset，
            # requests 会按 ISO-8859-1 解码，导致中文变成乱码。
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            model = chunk.get("model") or model
            if chunk.get("usage"):
                usage = chunk["usage"]
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            piece = delta.get("content")
            if piece:
                content_parts.append(piece)
                on_delta(piece)
            for item in delta.get("tool_calls") or []:
                index = int(item.get("index") or 0)
                slot = calls.setdefault(
                    index,
                    {
                        "id": "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                if item.get("id"):
                    slot["id"] = item["id"]
                function = item.get("function") or {}
                if function.get("name"):
                    slot["function"]["name"] += function["name"]
                if function.get("arguments"):
                    slot["function"]["arguments"] += function["arguments"]

        message = {"role": "assistant", "content": "".join(content_parts)}
        if calls:
            message["tool_calls"] = [calls[index] for index in sorted(calls)]
        return LLMResponse(message=message, usage=usage or {}, model=model)

    @staticmethod
    def _parse(response):
        data = response.json()
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError) as exc:
            raise LLMError("响应格式异常: {}".format(data)) from exc
        message = {k: v for k, v in message.items() if k in ALLOWED_MESSAGE_KEYS}
        message.setdefault("role", "assistant")
        return LLMResponse(
            message=message,
            usage=data.get("usage") or {},
            model=data.get("model", ""),
        )
