"""OpenAI 兼容的模型配置与最小客户端。

设计取舍：

* 只用标准库（``tomllib`` + ``urllib``），不引入第三方 SDK；换供应商只改配置里的
  ``base_url`` 与 ``model``。
* 密钥只放在 ``config/llm.toml``（已被 ``.gitignore`` 忽略），示例见
  ``config/llm.example.toml``；打印配置时 ``api_key`` 会被脱敏。
* ``build_llm`` 返回 :class:`~agent_runtime.runtime.planner.LLMPlanner` 需要的同步
  函数：入参完整 prompt，返回模型文本。模块本身不做重试，重试由规划器负责。
"""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

#: 默认配置文件位置（相对当前工作目录），可用 ``ARV_LLM_CONFIG`` 覆盖。
DEFAULT_LLM_CONFIG = Path("config/llm.toml")


class LLMConfigError(ValueError):
    """配置文件缺失、字段不合法，或密钥仍是占位符。"""


class LLMCallError(RuntimeError):
    """模型接口不可达、返回非 2xx 或响应结构不符合预期。"""


@dataclass(frozen=True, slots=True)
class LLMConfig:
    """一份可用的模型配置；``api_key`` 不参与任何日志输出。"""

    base_url: str
    api_key: str = field(repr=False)
    model: str
    provider: str = "openai-compatible"
    temperature: float = 0.0
    max_tokens: int = 2048
    timeout_s: float = 60.0
    extra_headers: Mapping[str, str] = field(default_factory=dict)


_PLACEHOLDER_MARKERS = ("替换", "your", "xxx", "<", "填入")


def _looks_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return not lowered or any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def default_config_path() -> Path:
    """配置文件解析顺序：``ARV_LLM_CONFIG`` > ``config/llm.toml``。"""
    env = os.getenv("ARV_LLM_CONFIG", "").strip()
    return Path(env) if env else DEFAULT_LLM_CONFIG


def load_llm_config(path: str | Path | None = None) -> LLMConfig:
    """读取并校验 TOML 配置；错误信息写成可照着修的中文。"""
    target = Path(path) if path is not None else default_config_path()
    if not target.is_file():
        raise LLMConfigError(
            f"找不到 LLM 配置文件：{target}。请复制 config/llm.example.toml 为 "
            "config/llm.toml，填入 base_url、api_key、model 后重试。"
        )
    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise LLMConfigError(f"配置文件不是合法 TOML：{target}（{exc}）") from exc

    base_url = str(raw.get("base_url", "")).strip()
    api_key = str(raw.get("api_key", "")).strip()
    model = str(raw.get("model", "")).strip()
    parsed_url = urlparse(base_url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.hostname:
        raise LLMConfigError("配置项 base_url 必须是完整的 http(s) URL")
    if parsed_url.query or parsed_url.fragment:
        raise LLMConfigError("配置项 base_url 不应带查询串或片段（拼路径会出错）")
    if parsed_url.scheme == "http" and parsed_url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise LLMConfigError("非本机模型服务必须使用 https，避免密钥明文传输")
    if not model:
        raise LLMConfigError("配置项 model 不能为空（例如 deepseek-chat、gpt-4o-mini）")
    if _looks_placeholder(api_key):
        raise LLMConfigError(
            "api_key 还是占位符。请把真实密钥写进 config/llm.toml 的 api_key 字段。"
        )

    headers_raw = raw.get("headers", {})
    if not isinstance(headers_raw, dict):
        raise LLMConfigError("配置项 headers 必须是表（[headers]）")
    headers = {str(k): str(v) for k, v in headers_raw.items()}

    try:
        temperature = float(raw.get("temperature", 0.0))
        max_tokens = int(raw.get("max_tokens", 2048))
        timeout_s = float(raw.get("timeout_s", 60.0))
    except (TypeError, ValueError) as exc:
        raise LLMConfigError("temperature/max_tokens/timeout_s 必须是数字") from exc
    if max_tokens <= 0 or timeout_s <= 0:
        raise LLMConfigError("max_tokens 与 timeout_s 必须大于 0")

    return LLMConfig(
        base_url=base_url.rstrip("/"),
        api_key=api_key,
        model=model,
        provider=str(raw.get("provider", "openai-compatible")),
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_s=timeout_s,
        extra_headers=headers,
    )


def redact(config: LLMConfig) -> dict[str, Any]:
    """给日志/命令行看的脱敏视图：密钥只留末四位。"""
    key = config.api_key
    tail = key[-4:] if len(key) > 8 else "****"
    return {
        "provider": config.provider,
        "base_url": config.base_url,
        "model": config.model,
        "temperature": config.temperature,
        "max_tokens": config.max_tokens,
        "timeout_s": config.timeout_s,
        "api_key": f"****{tail}",
    }


class OpenAICompatibleClient:
    """``POST {base_url}/chat/completions`` 的最小同步客户端。"""

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        #: 最近一次成功调用的 token 用量；供应商不返回 usage 时为 None。
        self.last_usage: dict[str, int] | None = None

    def complete(self, prompt: str, *, system: str | None = None) -> str:
        """发一次 chat 请求并返回 ``choices[0].message.content``。"""
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
            "User-Agent": "agent-runtime/0.1",
            **dict(self.config.extra_headers),
        }
        url = f"{self.config.base_url}/chat/completions"
        request = Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.config.timeout_s) as response:
                body = response.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            # 有的供应商会在错误体里回显 Authorization/密钥，先脱敏再进异常与日志。
            raise LLMCallError(
                f"模型接口返回 HTTP {exc.code}：{_redact(detail, self.config.api_key)}"
            ) from exc
        except URLError as exc:
            raise LLMCallError(f"无法连接模型接口 {url}：{exc.reason}") from exc
        except TimeoutError as exc:
            raise LLMCallError(f"模型接口超过 {self.config.timeout_s} 秒未响应") from exc

        try:
            data = json.loads(body)
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMCallError(
                f"模型响应结构不符合预期：{_redact(body[:300], self.config.api_key)}"
            ) from exc
        if not isinstance(content, str):
            raise LLMCallError(f"模型返回的 content 不是文本：{content!r}")
        usage = data.get("usage") if isinstance(data, dict) else None
        if isinstance(usage, dict):
            self.last_usage = {k: int(v) for k, v in usage.items() if isinstance(v, int)}
        return content


def _redact(text: str, secret: str) -> str:
    """把文本里出现的密钥替换成 ``***``；空密钥不处理。"""
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def estimate_cost(usage: Mapping[str, int] | None) -> float | None:
    """按环境变量里的单价估算美元成本；未配置单价时返回 None。

    单价单位是“美元 / 百万 token”：``ARV_PRICE_INPUT_PER_MTOK`` 与
    ``ARV_PRICE_OUTPUT_PER_MTOK``。价格是运维输入，不写死在代码里。
    """
    if not usage:
        return None
    try:
        price_in = float(os.environ.get("ARV_PRICE_INPUT_PER_MTOK") or "")
        price_out = float(os.environ.get("ARV_PRICE_OUTPUT_PER_MTOK") or "")
    except ValueError:
        return None
    prompt = int(usage.get("prompt_tokens", 0))
    completion = int(usage.get("completion_tokens", 0))
    return round(prompt / 1_000_000 * price_in + completion / 1_000_000 * price_out, 6)


def build_llm(config: LLMConfig) -> Callable[[str], str]:
    """返回规划器可直接注入的同步 ``llm(prompt) -> str``。"""
    client = OpenAICompatibleClient(config)
    return client.complete
