"""LLM 提供者：OpenAI 相容 API、本機 Ollama、離線 mock。

選擇規則（LLM_PROVIDER）：
  manual  預設；不呼叫任何模型，由 Grok Bot 撰寫後放入 staging/
  openai  使用 OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL
  ollama  使用本機 Ollama（OLLAMA_BASE_URL，預設 http://127.0.0.1:11434）
  mock    不呼叫任何模型，輸出會明確標記為 mock
  auto    有 OPENAI_API_KEY → openai；否則 Ollama 有在跑 → ollama；否則 mock
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from common import log


class LLMError(RuntimeError):
    pass


def _get_json(url: str, timeout: int = 3):
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ollama_models(base: str) -> list[str] | None:
    try:
        data = _get_json(base.rstrip("/") + "/api/tags", timeout=3)
        # Embedding models cannot write text, so never pick one as the default
        return [m["name"] for m in data.get("models", [])
                if (m.get("details") or {}).get("family") not in ("bert", "nomic-bert")]
    except Exception:
        return None


class Provider:
    name = "base"
    model = ""
    is_mock = False

    def complete(self, system: str, user: str, json_mode: bool = True) -> str:
        raise NotImplementedError

    def label(self) -> str:
        return f"{self.name}:{self.model}" if self.model else self.name


class MockProvider(Provider):
    name = "mock"
    model = "template"
    is_mock = True

    def complete(self, system: str, user: str, json_mode: bool = True) -> str:
        raise LLMError("mock 模式不呼叫模型")


class OpenAIProvider(Provider):
    name = "openai"

    def __init__(self, base_url: str, api_key: str, model: str, timeout: int):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def complete(self, system: str, user: str, json_mode: bool = True) -> str:
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0.4,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self.base_url + "/chat/completions", data=json.dumps(payload).encode("utf-8"),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                out = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            if json_mode and e.code in (400, 404, 422):
                # 有些相容服務不支援 response_format，拿掉再試一次
                return self.complete(system, user, json_mode=False)
            raise LLMError(f"OpenAI 相容 API 回應 {e.code}: {body}")
        except Exception as e:
            raise LLMError(f"OpenAI 相容 API 連線失敗: {type(e).__name__}: {e}")
        try:
            return out["choices"][0]["message"]["content"] or ""
        except Exception:
            raise LLMError("OpenAI 相容 API 回應格式不符預期")


class OllamaProvider(Provider):
    name = "ollama"

    def __init__(self, base_url: str, model: str, timeout: int, think: str = ""):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.think = think

    def complete(self, system: str, user: str, json_mode: bool = True) -> str:
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False,
            "options": {"temperature": 0.4, "num_ctx": 16384},
        }
        if json_mode:
            payload["format"] = "json"
        if self.think.lower() in ("true", "false"):
            payload["think"] = self.think.lower() == "true"
        req = urllib.request.Request(self.base_url + "/api/chat", data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                out = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            if "think" in payload and e.code == 400:
                self.think = ""
                return self.complete(system, user, json_mode)
            raise LLMError(f"Ollama 回應 {e.code}: {body}")
        except Exception as e:
            raise LLMError(f"Ollama 連線失敗: {type(e).__name__}: {e}")
        return (out.get("message") or {}).get("content") or ""


def choose_provider(env: dict, override: str | None, timeout: int) -> Provider:
    want = (override or env.get("LLM_PROVIDER") or "manual").strip().lower() or "manual"
    if want == "manual":
        raise LLMError(
            "目前是手動撰寫模式（manual），不會呼叫 Ollama 或其他模型。"
            "請交由 Grok Bot 從 data/hot.json 選題撰寫，將文章放入 staging/<slug>/ 後執行 ./pipeline.sh publish；"
            "或明確指定 --llm openai、--llm mock、--llm ollama。"
        )
    ollama_base = env.get("OLLAMA_BASE_URL") or "http://127.0.0.1:11434"

    def make_openai() -> Provider:
        key = env.get("OPENAI_API_KEY", "")
        model = env.get("OPENAI_MODEL", "")
        base = env.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
        if not model:
            raise LLMError("使用 OpenAI 相容 API 需要在 .env 設定 OPENAI_MODEL")
        if not key and "localhost" not in base and "127.0.0.1" not in base:
            raise LLMError("使用 OpenAI 相容 API 需要在 .env 設定 OPENAI_API_KEY")
        return OpenAIProvider(base, key, model, timeout)

    def make_ollama(required: bool) -> Provider | None:
        models = ollama_models(ollama_base)
        if models is None:
            if required:
                raise LLMError(f"連不到 Ollama（{ollama_base}）")
            return None
        model = env.get("OLLAMA_MODEL") or (models[0] if models else "")
        if not model:
            if required:
                raise LLMError("Ollama 沒有已下載的模型，請先 ollama pull 或設定 OLLAMA_MODEL")
            return None
        return OllamaProvider(ollama_base, model, timeout, env.get("OLLAMA_THINK") or "false")

    if want == "mock":
        p: Provider = MockProvider()
    elif want == "openai":
        p = make_openai()
    elif want == "ollama":
        p = make_ollama(required=True)
    elif want == "auto":
        if env.get("OPENAI_API_KEY"):
            p = make_openai()
        else:
            p = make_ollama(required=False) or MockProvider()
    else:
        raise LLMError(f"未知的 LLM_PROVIDER：{want}（可用 manual / auto / openai / ollama / mock）")
    if p.is_mock:
        log("[llm] 使用 MOCK 模式：不會呼叫任何語言模型，產出的文章會標記為「MOCK 模擬稿」")
    else:
        log(f"[llm] 使用 {p.label()}")
    return p


def extract_json(text: str) -> dict:
    """從模型回應中取出 JSON 物件（容忍程式碼圍欄或前後多餘文字）。"""
    t = (text or "").strip()
    fence = chr(96) * 3
    if t.startswith(fence):
        t = t.strip(chr(96)).strip()
        if t.lower().startswith("json"):
            t = t[4:]
    try:
        return json.loads(t)
    except Exception:
        pass
    start = t.find("{")
    end = t.rfind("}")
    if start >= 0 and end > start:
        return json.loads(t[start : end + 1])
    raise LLMError("模型回應不是有效的 JSON")
