"""OpenAI-compatible JSON 客户端。"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from app.config import llm_provider


JsonObject = dict[str, Any]
Validator = Callable[[JsonObject], JsonObject]
DEFAULT_CONNECT_TIMEOUT = 30.0
DEFAULT_READ_TIMEOUT = 120.0

ONLINE_PROVIDERS = {
    "openai",
    "openai-compatible",
    "openai_compatible",
    "compatible",
}


def _first_env(*names: str, default: str = "") -> str:
    for name in names:
        value = os.getenv(name)
        if value is not None and value.strip():
            return value.strip()
    return default


def get_llm_settings() -> dict[str, str]:
    """读取 LLM_* 配置，并兼容无前缀变量。"""

    return {
        "provider": llm_provider(),
        "base_url": _first_env("LLM_BASE_URL", "BASE_URL"),
        "api_key": _first_env("LLM_API_KEY", "API_KEY"),
        "model": _first_env("LLM_MODEL", "MODEL"),
        "connect_timeout": _first_env("LLM_CONNECT_TIMEOUT_SECONDS", default=str(DEFAULT_CONNECT_TIMEOUT)),
        "read_timeout": _first_env("LLM_READ_TIMEOUT_SECONDS", default=str(DEFAULT_READ_TIMEOUT)),
    }


def _timeout_seconds(value: float | str, name: str) -> float:
    try:
        seconds = float(value)
    except (ValueError, TypeError):
        raise ValueError(f"{name}须为有限正数秒") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{name}须为有限正数秒")
    return seconds


def _strict_json_object(text: str) -> JsonObject:
    def reject_constant(value: str) -> None:
        raise ValueError(f"JSON 不允许常量 {value}")

    parsed = json.loads(text, parse_constant=reject_constant)
    if not isinstance(parsed, dict):
        raise ValueError("模型输出必须是 JSON 对象")
    return parsed


def _safe_error(error: Exception) -> str:
    message = " ".join(str(error).split())
    return message[:240] or error.__class__.__name__


class LLMConfigurationError(ValueError):
    """可展示给管理员的配置错误。"""


class LLMRequestError(ValueError):
    """可展示的模型请求错误，不包含地址、凭证或响应正文。"""


class LLMClient:
    """同步调用配置的模型，并验证返回的 JSON。"""

    def __init__(
        self,
        *,
        provider: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        connect_timeout: float | str | None = None,
        read_timeout: float | str | None = None,
    ) -> None:
        settings = get_llm_settings()
        self.provider = (provider or settings["provider"]).lower()
        self.base_url = (base_url if base_url is not None else settings["base_url"]).strip()
        self.api_key = api_key if api_key is not None else settings["api_key"]
        self.model = (model if model is not None else settings["model"]).strip()
        base_timeout = _timeout_seconds(timeout if timeout is not None else 30.0, "timeout")
        self.timeout = httpx.Timeout(
            base_timeout,
            connect=_timeout_seconds(connect_timeout if connect_timeout is not None else
                                     timeout if timeout is not None else settings["connect_timeout"], "LLM_CONNECT_TIMEOUT_SECONDS"),
            read=_timeout_seconds(read_timeout if read_timeout is not None else
                                  timeout if timeout is not None else settings["read_timeout"], "LLM_READ_TIMEOUT_SECONDS"),
        )

    def generate_json(
        self,
        *,
        messages: list[dict[str, str]],
        validator: Validator | None = None,
    ) -> dict[str, Any]:
        """返回包含 content 和调用元数据的普通 dict。"""

        validate = validator or self._identity_validator
        config_error = self._configuration_error()
        if config_error:
            raise LLMConfigurationError(config_error)

        try:
            content = validate(self._request_json(messages))
            return {
                "content": content,
                "meta": {
                    "requested_provider": self.provider,
                    "provider": "openai_compatible",
                    "model": self.model,
                    "fallback": False,
                    "fallback_reason": None,
                },
            }
        except httpx.HTTPStatusError as error:
            raise LLMRequestError(f"模型服务返回 HTTP {error.response.status_code}，请检查服务状态或配置") from error
        except httpx.RequestError as error:
            reason = "模型请求超时" if isinstance(error, httpx.TimeoutException) else "模型连接失败"
            raise LLMRequestError(f"{reason}（{type(error).__name__}），请检查网络或稍后重试") from error
        except Exception as error:
            # 不把 HTTP 错误中的 URL、响应正文或凭证带入日志。
            raise ValueError(f"在线模型调用失败（{type(error).__name__}），请检查配置后重试") from error

    def _configuration_error(self) -> str | None:
        if self.provider in {"disabled", "mock"}:
            return "在线模型尚未启用，请在设置中配置模型接口"
        if self.provider not in ONLINE_PROVIDERS:
            return "模型提供方无效，请在设置中选择 OpenAI-compatible"
        if not self.api_key:
            return "未配置 API Key"
        if not self.base_url:
            return "未配置 Base URL"
        if not self.model:
            return "未配置模型名称"
        return None

    def _request_json(self, messages: list[dict[str, str]]) -> JsonObject:
        endpoint = self._chat_completions_url()
        response = httpx.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": self.model,
                "messages": messages,
                "temperature": 0,
                "response_format": {"type": "json_object"},
            },
            timeout=self.timeout,
        )
        response.raise_for_status()
        envelope = _strict_json_object(response.text)
        choices = envelope.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("模型响应缺少 choices")
        first_choice = choices[0]
        if not isinstance(first_choice, Mapping):
            raise ValueError("模型响应 choices[0] 格式错误")
        message = first_choice.get("message")
        if not isinstance(message, Mapping):
            raise ValueError("模型响应缺少 message")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("模型响应 content 为空")
        return _strict_json_object(content)

    def _chat_completions_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    @staticmethod
    def _identity_validator(value: JsonObject) -> JsonObject:
        if not isinstance(value, dict):
            raise ValueError("结果必须是 dict")
        return value


def create_llm_client(**overrides: Any) -> LLMClient:
    return LLMClient(**overrides)
