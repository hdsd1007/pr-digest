"""Read one secret from the environment (GitHub Actions) or from .env (local runs). Values are never printed."""
import os
from pathlib import Path

ENV_PATH = Path(__file__).parent / ".env"


def get(name):
    if os.environ.get(name):
        return os.environ[name]
    try:
        with open(ENV_PATH, encoding="utf-8") as f:
            for line in f:
                key, _, value = line.strip().partition("=")
                if key.strip() == name:
                    return value.strip().strip("\"'")
    except FileNotFoundError:
        pass
    return None
