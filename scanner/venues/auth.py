"""API keys and request signing for Kalshi and Polymarket US (keys come from environment variables / .env)."""
import base64, os, time
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def need(*names):
    """Stop with a clear message if any of these environment variables is missing."""
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise SystemExit(f"missing {', '.join(missing)}: this script needs API keys. "
                         "Copy .env.example to .env and fill them in (scanner.run and gemini_scan need none).")


def load_kalshi_key():
    """Kalshi private key from KALSHI_PRIVATE_KEY (the key text) or KALSHI_PRIVATE_KEY_PATH (a .pem file)."""
    text = os.environ.get("KALSHI_PRIVATE_KEY")
    if not text:
        need("KALSHI_PRIVATE_KEY_PATH")
        with open(os.environ["KALSHI_PRIVATE_KEY_PATH"], "rb") as f:
            raw = f.read()
        try:
            return serialization.load_pem_private_key(raw, password=None)
        except ValueError:
            text = raw.decode()
    body = "".join(line for line in text.replace("\\n", "\n").splitlines() if "-----" not in line)
    body = "".join(body.split()).strip('"').strip("'")
    return serialization.load_der_private_key(base64.b64decode(body), password=None)


def kalshi_sign(key, key_id, method, path):
    """Kalshi: sign timestamp_ms + method + path (RSA-PSS SHA-256, or Ed25519 for Ed25519 keys)."""
    ts = str(int(time.time() * 1000)); msg = (ts + method + path).encode()
    if isinstance(key, Ed25519PrivateKey):
        sig = key.sign(msg)
    else:
        sig = key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                       hashes.SHA256())
    return {"KALSHI-ACCESS-KEY": key_id, "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
            "KALSHI-ACCESS-TIMESTAMP": ts}


def poly_key(secret_b64):
    raw = base64.b64decode(secret_b64)
    return Ed25519PrivateKey.from_private_bytes(raw[:32])     # 64-byte keys carry the 32-byte seed first


def poly_sign(key, key_id, method, path):
    """Polymarket US: Ed25519-sign timestamp_ms + method + path."""
    ts = str(int(time.time() * 1000))
    sig = key.sign(f"{ts}{method}{path}".encode())
    return {"X-PM-Access-Key": key_id, "X-PM-Timestamp": ts, "X-PM-Signature": base64.b64encode(sig).decode()}
