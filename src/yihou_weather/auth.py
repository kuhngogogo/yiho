"""Generate an in-memory QWeather Bearer token using PyJWT."""

from datetime import UTC, datetime

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from .config import Config, ConfigError, read_private_file


def create_token(config: Config, *, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    if now.utcoffset() is None:
        raise ValueError("JWT signing time must be timezone-aware.")
    stamp = int(now.timestamp())
    pem = read_private_file(config.private_key_path, "the QWeather private key")
    try:
        key = load_pem_private_key(pem, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise ConfigError("Cannot load the QWeather Ed25519 private key.") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise ConfigError("The QWeather private key must use Ed25519.")
    return jwt.encode(
        {"iss": config.developer_id, "sub": config.project_id,
         "iat": stamp - 30, "exp": stamp + 600},
        key,
        algorithm="EdDSA",
        headers={"kid": config.credential_id},
    )
