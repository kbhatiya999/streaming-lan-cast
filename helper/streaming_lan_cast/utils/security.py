"""Authentication token generation and file security hardening."""

import logging
import os
import secrets
from typing import Tuple

from ..config import (
    TOKEN_DIR,
    TOKEN_FILE,
)
from ..core.platform import PLATFORM


def load_or_create_token() -> str:
    """Load or generate the shared authentication secret token."""
    os.makedirs(TOKEN_DIR, exist_ok=True)
    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, "r", encoding="utf-8") as f:
                tok = f.read().strip()
                if len(tok) >= 16:
                    return tok
        except Exception:
            pass
    tok = secrets.token_hex(16)
    try:
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tok + "\n")
    except Exception as e:
        logging.getLogger("slc.security").error(f"token: could not write {TOKEN_FILE}: {e}")
    return tok


def secure_token_file() -> Tuple[bool, str]:
    """Harden the token file to owner-only and report whether it is safe."""
    return PLATFORM.secure_file_permissions(TOKEN_FILE, dirpath=TOKEN_DIR)
