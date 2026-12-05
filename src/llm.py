"""OpenRouter client: one pinned model, fallbacks, disk cache, rate limiting."""
import hashlib
import json
import os
import pathlib
import time

import requests
from dotenv import load_dotenv
from openai import OpenAI, RateLimitError
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

load_dotenv()  # reads the keys from .env

client = OpenAI(base_url="https://openrouter.ai/api/v1",
                api_key=os.environ["OPENROUTER_API_KEY"])
MAIN = os.environ.get("CODESIGHT_MODEL", "")  # pinned ':free' model ID, logged with results
FALLBACKS = [m for m in os.environ.get("CODESIGHT_FALLBACKS", "").split(",") if m]
JUDGE = os.environ.get("CODESIGHT_JUDGE_MODEL", "")  # different model family, used only for grading
CACHE = pathlib.Path("data/llm_cache")
CACHE.mkdir(parents=True, exist_ok=True)
_last = 0.0


def list_free_tool_models():
    """Free models that support tool calling."""
    models = requests.get("https://openrouter.ai/api/v1/models", timeout=30).json()["data"]
    return sorted(m["id"] for m in models
                  if m["id"].endswith(":free") and "tools" in m.get("supported_parameters", []))


@retry(retry=retry_if_exception_type(RateLimitError),
       wait=wait_exponential(min=4, max=60), stop=stop_after_attempt(5))
def _call(**kw):
    global _last
    time.sleep(max(0, 3.1 - (time.time() - _last)))  # stay under 20 requests/minute
    _last = time.time()
    extra = {"models": [kw["model"], *FALLBACKS]} if FALLBACKS else {}
    return client.chat.completions.create(**kw, extra_body=extra)


def chat(messages, tools=None, model=None, temperature=0):
    model = model or MAIN
    raw = json.dumps([model, messages, tools, temperature], sort_keys=True)
    key = hashlib.sha256(raw.encode()).hexdigest()
    f = CACHE / f"{key}.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))  # never pay for the same call twice
    kw = dict(model=model, messages=messages, temperature=temperature)
    if tools:
        kw["tools"] = tools
    r = _call(**kw)
    out = {"model": r.model, "message": r.choices[0].message.model_dump()}
    f.write_text(json.dumps(out), encoding="utf-8")
    return out