"""LLM 配置加载、OpenAI 兼容客户端与 CLI 自检的离线测试。

全部用本地 ``http.server`` 伪模型，不联网、不需要真实密钥。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from agent_runtime.cli import main
from agent_runtime.llm import (
    LLMCallError,
    LLMConfigError,
    build_llm,
    load_llm_config,
    redact,
)

CONFIG_TEXT = """
provider = "openai-compatible"
base_url = "http://127.0.0.1:{port}/v1"
api_key = "sk-test-1234567890"
model = "test-model"
temperature = 0.2
max_tokens = 128
timeout_s = 5.0
[headers]
"X-Test" = "yes"
"""


class _Handler(BaseHTTPRequestHandler):
    """记录请求并返回可配置的 chat 响应。"""

    requests: ClassVar[list[dict]] = []
    status = 200
    content = "可用"

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).requests.append(
            {"path": self.path, "headers": dict(self.headers), "body": body}
        )
        payload = json.dumps(
            {"choices": [{"message": {"content": type(self).content}}]},
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture()
def fake_server():
    """起一个本地 chat 服务，yield (base_url, 记录列表)。"""
    _Handler.requests = []
    _Handler.status = 200
    _Handler.content = "可用"
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", _Handler.requests
    finally:
        server.shutdown()
        server.server_close()


def _write_config(tmp_path: Path, port: int) -> Path:
    path = tmp_path / "llm.toml"
    path.write_text(CONFIG_TEXT.format(port=port), encoding="utf-8")
    return path


def test_load_config_and_redact(tmp_path: Path, fake_server) -> None:
    base_url, _ = fake_server
    path = _write_config(tmp_path, int(base_url.rsplit(":", 1)[1].split("/")[0]))
    config = load_llm_config(path)
    assert config.model == "test-model"
    assert config.temperature == 0.2
    assert config.extra_headers == {"X-Test": "yes"}
    view = redact(config)
    assert view["api_key"].startswith("****")
    assert "sk-test-1234567890" not in json.dumps(view)


def test_missing_file_has_actionable_message(tmp_path: Path) -> None:
    with pytest.raises(LLMConfigError, match="llm.example.toml"):
        load_llm_config(tmp_path / "nope.toml")


def test_placeholder_key_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "llm.toml"
    path.write_text(
        'base_url = "http://127.0.0.1:1/v1"\napi_key = "sk-替换为你的密钥"\nmodel = "m"\n',
        encoding="utf-8",
    )
    with pytest.raises(LLMConfigError, match="占位符"):
        load_llm_config(path)


def test_client_posts_openai_payload(tmp_path: Path, fake_server) -> None:
    base_url, requests = fake_server
    port = int(base_url.split(":")[2].split("/")[0])
    config = load_llm_config(_write_config(tmp_path, port))
    assert build_llm(config)("你好") == "可用"
    assert len(requests) == 1
    sent = requests[0]
    assert sent["path"] == "/v1/chat/completions"
    assert sent["body"]["model"] == "test-model"
    assert sent["body"]["temperature"] == 0.2
    assert sent["headers"]["Authorization"] == "Bearer sk-test-1234567890"
    assert sent["headers"]["X-Test"] == "yes"


def test_client_reports_http_error(tmp_path: Path, fake_server) -> None:
    base_url, _ = fake_server
    port = int(base_url.split(":")[2].split("/")[0])
    _Handler.status = 401
    config = load_llm_config(_write_config(tmp_path, port))
    with pytest.raises(LLMCallError, match="HTTP 401"):
        build_llm(config)("你好")


def test_cli_llm_check(tmp_path: Path, fake_server, capsys) -> None:
    base_url, _ = fake_server
    port = int(base_url.split(":")[2].split("/")[0])
    path = _write_config(tmp_path, port)
    code = main(["llm-check", "--config", str(path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "可用" in out
    assert "sk-test-1234567890" not in out


def test_cli_plan_with_llm_config(tmp_path: Path, fake_server, capsys) -> None:
    base_url, _ = fake_server
    port = int(base_url.split(":")[2].split("/")[0])
    path = _write_config(tmp_path, port)
    _Handler.content = json.dumps(
        {
            "steps": [
                {"step_id": "s1", "kind": "tool", "tool": "web_search", "args": {"query": "x"}},
                {"step_id": "s2", "kind": "finalize"},
            ]
        }
    )
    code = main(["plan", "--llm-config", str(path), "--task", "测试"])
    out = capsys.readouterr().out
    assert code == 0
    assert "s1" in out and "s2" in out
    assert "使用模型：test-model" in out


def test_estimate_cost_uses_env_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_runtime.llm import estimate_cost

    monkeypatch.setenv("ARV_PRICE_INPUT_PER_MTOK", "0.5")
    monkeypatch.setenv("ARV_PRICE_OUTPUT_PER_MTOK", "2.0")
    cost = estimate_cost({"prompt_tokens": 1_000_000, "completion_tokens": 500_000})
    assert cost == 1.5
    monkeypatch.delenv("ARV_PRICE_OUTPUT_PER_MTOK")
    assert estimate_cost({"prompt_tokens": 1}) is None
    assert estimate_cost(None) is None
