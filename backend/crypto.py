import os
from pathlib import Path
from cryptography.fernet import Fernet

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def _load_env_file():
    """Loads key=value pairs from the root .env file into os.environ."""
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


_load_env_file()

FERNET_KEY = os.getenv("FERNET_KEY")
if not FERNET_KEY:
    raise RuntimeError("FERNET_KEY is missing in .env! Generate one using Fernet.generate_key().")

_fernet = Fernet(FERNET_KEY.encode("utf-8"))


def encrypt_value(plain_text: str) -> str:
    """Encrypts a secret string before saving it to PostgreSQL."""
    return _fernet.encrypt(plain_text.encode("utf-8")).decode("utf-8")


def decrypt_value(cipher_text: str) -> str:
    """Decrypts an encrypted secret from PostgreSQL before passing it to Docker."""
    return _fernet.decrypt(cipher_text.encode("utf-8")).decode("utf-8")