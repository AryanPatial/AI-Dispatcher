"""One small client for two LLM providers, with a hard spend cap.

- OpenAI is called over plain HTTPS (urllib), so no extra package is needed.
- Claude is called through Amazon Bedrock with boto3.
Only the standard library + boto3 are used, so this same file runs inside AWS Lambda.

Every call's cost is added to a ledger file. Before each call we check the total;
if it is over SPEND_CAP_USD, we refuse to call the API at all.
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Prices in USD per 1M tokens (input, output), from the providers' price pages, Dec 2026.
# Image input is billed as input tokens; the APIs report them in the usage numbers.
PRICES = {
    "gpt-4o-mini": (0.15, 0.60),
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": (1.00, 5.00),
    "us.amazon.nova-lite-v1:0": (0.06, 0.24),
    "us.amazon.nova-pro-v1:0": (0.80, 3.20),
}
SHORT_NAME = {
    "gpt-4o-mini": "gpt-4o-mini",
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": "claude-haiku-4.5",
    "us.amazon.nova-lite-v1:0": "nova-lite",
    "us.amazon.nova-pro-v1:0": "nova-pro",
}


def load_env(path=ROOT / ".env"):
    """Read KEY=VALUE lines from .env into os.environ (does not overwrite)."""
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


class SpendCapReached(Exception):
    pass


class Ledger:
    """Append-only record of every paid call. Total spend = sum of the file."""

    def __init__(self, path=None):
        default = ROOT / "results" / "spend_ledger.jsonl"
        self.path = Path(path or os.environ.get("LEDGER_PATH", default))
        self.cap = float(os.environ.get("SPEND_CAP_USD", "3.00"))

    def total(self):
        if not self.path.exists():
            return 0.0
        return sum(json.loads(l)["usd"] for l in self.path.read_text().splitlines() if l.strip())

    def check(self):
        spent = self.total()
        if spent >= self.cap:
            raise SpendCapReached(f"Spent ${spent:.4f}, cap is ${self.cap:.2f}. Stopping.")

    def add(self, model, tokens_in, tokens_out, tag=""):
        p_in, p_out = PRICES[model]
        usd = tokens_in / 1e6 * p_in + tokens_out / 1e6 * p_out
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as f:
            f.write(json.dumps({"t": round(time.time()), "model": model, "in": tokens_in,
                                "out": tokens_out, "usd": usd, "tag": tag}) + "\n")
        return usd


def _openai(model, system, user, max_tokens, images=()):
    key = os.environ["OPENAI_API_KEY"]
    content = [{"type": "text", "text": user}] + [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(b).decode(), "detail": "high"}}
        for b in images]
    body = json.dumps({
        "model": model,
        "temperature": 0,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": content if images else user}],
    }).encode()
    req = urllib.request.Request("https://api.openai.com/v1/chat/completions", data=body,
                                 headers={"Authorization": f"Bearer {key}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        d = json.load(r)
    u = d["usage"]
    return d["choices"][0]["message"]["content"], u["prompt_tokens"], u["completion_tokens"]


_bedrock = None


def _claude_client():
    global _bedrock
    if _bedrock is None:
        import boto3
        from botocore.config import Config
        _bedrock = boto3.client("bedrock-runtime",
                                region_name=os.environ.get("AWS_REGION", "us-east-2"),
                                config=Config(read_timeout=300, retries={"max_attempts": 10, "mode": "adaptive"}))
    return _bedrock


def _claude(model, system, user, max_tokens, images=()):
    _claude_client()
    body = json.dumps({
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": max_tokens,
        "temperature": 0,
        "system": system,
        "messages": [{"role": "user", "content": [
            *[{"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                           "data": base64.b64encode(b).decode()}} for b in images],
            {"type": "text", "text": user}]}],
    })
    r = _bedrock.invoke_model(modelId=model, body=body, contentType="application/json")
    d = json.loads(r["body"].read())
    text = "".join(b.get("text", "") for b in d["content"])
    return text, d["usage"]["input_tokens"], d["usage"]["output_tokens"]


def _nova(model, system, user, max_tokens, images=()):
    """Amazon Nova through the Bedrock Converse API (text only here)."""
    r = _claude_client().converse(modelId=model, system=[{"text": system}],
                          messages=[{"role": "user", "content": [{"text": user}]}],
                          inferenceConfig={"maxTokens": max_tokens, "temperature": 0})
    text = "".join(c.get("text", "") for c in r["output"]["message"]["content"])
    return text, r["usage"]["inputTokens"], r["usage"]["outputTokens"]


def _retryable(e):
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (429, 500, 502, 503, 504)
    name = type(e).__name__
    msg = str(e)
    return name in ("ThrottlingException", "ServiceUnavailableException", "ModelNotReadyException",
                    "TimeoutError", "URLError", "ReadTimeoutError") or "Throttling" in msg or "timed out" in msg


def call(model, system, user, max_tokens=2000, ledger=None, tag="", tries=5, images=()):
    """Call a model and return (text, usd). Retries on rate limits with back-off.
    images: PNG bytes to show the model (both providers read images)."""
    ledger = ledger or Ledger()
    ledger.check()
    fn = _openai if model.startswith("gpt") else _nova if "nova" in model else _claude
    for attempt in range(tries):
        try:
            text, t_in, t_out = fn(model, system, user, max_tokens, images)
            usd = ledger.add(model, t_in, t_out, tag)
            return text, usd
        except Exception as e:
            if attempt == tries - 1 or not _retryable(e):
                raise
            time.sleep(min(60, 5 * 2 ** attempt))


def parse_json(text):
    """Models sometimes wrap JSON in ``` fences or add a sentence. Take the outer {...}."""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in model output")
    return json.loads(text[start:end + 1])
