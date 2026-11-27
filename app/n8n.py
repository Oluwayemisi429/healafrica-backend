"""Backend to n8n. The webhook body carries ids only, never personal data. n8n calls back for anything else."""
import hashlib, hmac, json, time
import httpx


def sign(secret: str, ts: str, body: bytes) -> str:
    return hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()


def verify(secret: str, ts: str, body: bytes, signature: str, tolerance: int = 300) -> bool:
    try:
        if abs(time.time() - int(ts)) > tolerance:
            return False
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(sign(secret, ts, body), signature or "")


def default_post(url: str, headers: dict, body: bytes) -> int:
    return httpx.post(url, content=body, headers=headers, timeout=10).status_code


def trigger(settings, post, payload: dict):
    """Returns (ok, error_text). Never raises, so a dead n8n can never lose a registration."""
    if not settings.n8n_webhook_url:
        return False, "n8n_not_configured"
    body = json.dumps(payload, separators=(",", ":")).encode()
    ts = str(int(time.time()))
    headers = {"Content-Type": "application/json", "X-HA-Timestamp": ts,
               "X-HA-Signature": sign(settings.n8n_shared_secret, ts, body), "X-N8N-Auth": settings.n8n_header_key}
    try:
        code = post(settings.n8n_webhook_url, headers, body)
        return (200 <= code < 300), (None if 200 <= code < 300 else f"n8n_status_{code}")
    except Exception as e:  # network errors, timeouts
        return False, f"n8n_error:{type(e).__name__}"
