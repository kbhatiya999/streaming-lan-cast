"""Authentication token generation and file security hardening (legacy delegation layer)."""

from typing import Tuple

from ..core.lifecycle import ensure_auth_token


def load_or_create_token() -> str:
    """Load or generate the shared authentication secret token."""
    token, _, _ = ensure_auth_token()
    return token


def secure_token_file() -> Tuple[bool, str]:
    """Harden the token file to owner-only and report whether it is safe."""
    _, is_secure, detail = ensure_auth_token()
    return is_secure, detail
