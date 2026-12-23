"""The password lock. AES-256-GCM; the key comes from DIGEST_PASSWORD with PBKDF2-SHA256.

- data/<repo>/  <->  vault/<repo>.enc   (what the public repo stores)
- the site data  ->  a sealed JSON blob   (what the public site shows; the browser opens it with the password)
"""
import base64
import hashlib
import io
import os
import zipfile
from pathlib import Path

import envfile

ITERATIONS = 300_000  # slows down password guessing; the browser does the same work once per device
MAGIC = b"PRD1"


def password():
    pw = envfile.get("DIGEST_PASSWORD")
    if not pw:
        raise SystemExit("DIGEST_PASSWORD is not set (environment or .env).")
    return pw


def derive(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, ITERATIONS, 32)


def _aesgcm(key):
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise SystemExit("The lock needs the 'cryptography' package (pip install cryptography).") from None
    return AESGCM(key)


def seal(key, plain):
    nonce = os.urandom(12)
    return nonce, _aesgcm(key).encrypt(nonce, plain, None)  # ciphertext ends with the 16-byte tag, as WebCrypto expects


def unseal(key, nonce, sealed):
    from cryptography.exceptions import InvalidTag
    try:
        return _aesgcm(key).decrypt(nonce, sealed, None)
    except InvalidTag:
        raise SystemExit("Wrong DIGEST_PASSWORD: the locked data does not open. Nothing was changed.") from None


def lock_dir(src, dest, pw):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(Path(src).rglob("*")):
            if p.is_file():
                z.write(p, p.relative_to(src).as_posix())
    salt = os.urandom(16)
    nonce, sealed = seal(derive(pw, salt), buf.getvalue())
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(MAGIC + salt + nonce + sealed)


def unlock_dir(src, dest, pw):
    raw = Path(src).read_bytes()
    if raw[:4] != MAGIC:
        raise SystemExit(f"{src} is not a pr-digest vault file.")
    plain = unseal(derive(pw, raw[4:20]), raw[20:32], raw[32:])
    dest = Path(dest).resolve()
    with zipfile.ZipFile(io.BytesIO(plain)) as z:
        for name in z.namelist():
            target = (dest / name).resolve()
            if dest not in target.parents:  # never write outside data/<repo>/
                raise SystemExit(f"vault entry outside the data folder: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(z.read(name))
        return len(z.namelist())


def seal_page(plain, pw, salt_b64):
    """A fixed salt per site, so the key a browser remembers keeps working after each daily build."""
    salt = base64.b64decode(salt_b64)
    nonce, sealed = seal(derive(pw, salt), plain)
    b64 = lambda b: base64.b64encode(b).decode("ascii")
    return {"v": 1, "iter": ITERATIONS, "salt": salt_b64, "nonce": b64(nonce), "ct": b64(sealed)}
