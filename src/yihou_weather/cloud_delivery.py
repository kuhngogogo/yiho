"""Deliver a single PNG to one fixed ZECTRIX Cloud slot under the Runtime lock."""

from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import StrEnum
import hashlib
import json
from pathlib import Path
import re

import requests

from .config import CloudConfig, ConfigError, read_private_file
from .png import read_png
from .state import StateError, atomic_write

API_ROOT = "https://cloud.zectrix.com/open/v1/devices"
DIGEST = re.compile("[0-9a-f]{64}")
MAX_ATTEMPTS = 2


class DeliveryStatus(StrEnum):
    IN_FLIGHT = "in_flight"
    ACCEPTED = "cloud_accepted"
    REJECTED = "rejected"
    UNKNOWN = "outcome_unknown"


class Reason(StrEnum):
    AUTH = "authentication"
    TARGET = "target_not_found"
    REQUEST = "request_rejected"
    BUSINESS = "business_rejected"
    RATE_LIMIT = "rate_limited"
    CONNECT_TIMEOUT = "connect_timeout"
    NETWORK = "network_outcome_unknown"
    READ_TIMEOUT = "read_timeout"
    RESPONSE = "response_outcome_unknown"
    PAGE_MISMATCH = "page_mismatch"
    INTERRUPTED = "interrupted_upload"


@dataclass(frozen=True)
class DeliveryRecord:
    frame: str
    status: DeliveryStatus
    attempts: int
    reason: Reason | None = None
    accepted_sha256: str | None = None
    cloud_accepted_at: str | None = None
    retry_at: str | None = None


def _instant(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError
    return result


def _rate_limit_until(value: str | None, now: datetime) -> datetime:
    try:
        if value and value.isascii() and value.isdecimal():
            return now + timedelta(seconds=int(value))
        if value:
            time = parsedate_to_datetime(value)
            if time.utcoffset() is None:
                time = time.replace(tzinfo=UTC)
            return max(now, time)
    except OverflowError:
        return datetime.max.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        pass
    return now + timedelta(seconds=60)


class CloudDelivery:
    def __init__(self, directory: Path, config: CloudConfig, *, clock):
        if not config.enabled:
            raise ConfigError("Cloud delivery requires cloud.enabled=true.")
        try:
            key = read_private_file(config.api_key_file, "ZECTRIX API Key").decode("ascii").strip()
        except UnicodeError:
            raise ConfigError("Invalid ZECTRIX API Key format.") from None
        if not re.fullmatch(r"zt_[a-zA-Z0-9_-]+", key):
            raise ConfigError("Invalid ZECTRIX API Key format.")
        device = config.device_id.upper()
        target = hashlib.sha256(f"{device}/{config.page_id}".encode()).hexdigest()
        self.path = directory / f"cloud-{target}.json"
        self.page = str(config.page_id)
        self._url = f"{API_ROOT}/{device}/display/image"
        self._key = key
        self.clock = clock

    def _read(self) -> DeliveryRecord | None:
        if not self.path.exists() and not self.path.is_symlink():
            return None
        try:
            record = DeliveryRecord(**json.loads(read_private_file(self.path, "Cloud delivery state")))
            if (not DIGEST.fullmatch(record.frame)
                    or type(record.attempts) is not int or not 1 <= record.attempts <= MAX_ATTEMPTS):
                raise ValueError
            if record.accepted_sha256 is not None and not DIGEST.fullmatch(record.accepted_sha256):
                raise ValueError
            for value in (record.cloud_accepted_at, record.retry_at):
                if value is not None:
                    _instant(value)
            status = DeliveryStatus(record.status)
            reason = Reason(record.reason) if record.reason is not None else None
            if (status == DeliveryStatus.ACCEPTED
                    and (record.accepted_sha256 != record.frame or record.cloud_accepted_at is None or reason)):
                raise ValueError
            if (record.accepted_sha256 is None) != (record.cloud_accepted_at is None):
                raise ValueError
            if record.retry_at is not None and (
                status != DeliveryStatus.REJECTED or reason not in (Reason.RATE_LIMIT, Reason.CONNECT_TIMEOUT)
            ):
                raise ValueError
            return replace(record, status=status, reason=reason)
        except (ConfigError, ValueError, TypeError, RecursionError):
            raise StateError("Invalid Cloud delivery state. Verify the target slot before resuming.") from None

    def _save(self, record: DeliveryRecord) -> DeliveryRecord:
        atomic_write(self.path, (json.dumps(asdict(record), sort_keys=True) + "\n").encode())
        return record

    def send(self, path: Path, digest: str) -> DeliveryRecord:
        """Attempt delivery once if eligible. Caller holds the local run lock."""
        if not DIGEST.fullmatch(digest):
            raise ValueError("Invalid PNG digest.")
        previous = self._read()
        now = self.clock()
        if previous is not None:
            if previous.status == DeliveryStatus.IN_FLIGHT:
                return self._save(replace(previous, status=DeliveryStatus.UNKNOWN, reason=Reason.INTERRUPTED))
            if previous.status == DeliveryStatus.UNKNOWN:
                return previous  # Fence this target until the operator verifies the slot.
            if previous.accepted_sha256 == digest:
                return DeliveryRecord(digest, DeliveryStatus.ACCEPTED, 1,
                                      accepted_sha256=digest, cloud_accepted_at=previous.cloud_accepted_at)
            if previous.retry_at and now < _instant(previous.retry_at) and (
                previous.frame == digest or previous.reason == Reason.RATE_LIMIT
            ):
                return previous
            if previous.frame == digest and (not previous.retry_at or previous.attempts >= MAX_ATTEMPTS):
                return previous

        data, actual = read_png(path)
        if actual != digest:
            raise ValueError("NOTE4 PNG changed before delivery.")
        attempts = previous.attempts + 1 if previous and previous.frame == digest else 1
        pending = self._save(DeliveryRecord(
            digest, DeliveryStatus.IN_FLIGHT, attempts,
            accepted_sha256=previous.accepted_sha256 if previous else None,
            cloud_accepted_at=previous.cloud_accepted_at if previous else None,
        ))
        status, reason, retry_at = self._post(data)
        record = replace(pending, status=status, reason=reason, retry_at=retry_at)
        if status == DeliveryStatus.ACCEPTED:
            record = replace(record, accepted_sha256=digest, cloud_accepted_at=self.clock().isoformat())
        return self._save(record)

    def _post(self, data: bytes) -> tuple[DeliveryStatus, Reason | None, str | None]:
        with requests.Session() as session:
            session.trust_env = False
            session.mount("https://", requests.adapters.HTTPAdapter(max_retries=0))
            try:
                with session.post(
                    self._url, headers={"X-API-Key": self._key},
                    files={"images": ("weather.png", data, "image/png")},
                    data={"pageId": self.page, "bitDepth": "1", "dither": "false"},
                    timeout=(5, 15), verify=True, allow_redirects=False,
                ) as response:
                    return self._response(response)
            except requests.ConnectTimeout:
                retry = (self.clock() + timedelta(seconds=5)).isoformat()
                return DeliveryStatus.REJECTED, Reason.CONNECT_TIMEOUT, retry
            except requests.ReadTimeout:
                return DeliveryStatus.UNKNOWN, Reason.READ_TIMEOUT, None
            except requests.RequestException:
                return DeliveryStatus.UNKNOWN, Reason.NETWORK, None

    def _response(self, response: requests.Response) -> tuple[DeliveryStatus, Reason | None, str | None]:
        status = response.status_code
        if status == 429:
            retry = _rate_limit_until(response.headers.get("Retry-After"), self.clock()).isoformat()
            return DeliveryStatus.REJECTED, Reason.RATE_LIMIT, retry
        if status in (401, 403):
            return DeliveryStatus.REJECTED, Reason.AUTH, None
        if status == 404:
            return DeliveryStatus.REJECTED, Reason.TARGET, None
        if status in (400, 413, 415, 422):
            return DeliveryStatus.REJECTED, Reason.REQUEST, None
        if not 200 <= status < 300:
            return DeliveryStatus.UNKNOWN, Reason.RESPONSE, None
        try:
            body = response.json()
        except (ValueError, RecursionError):
            return DeliveryStatus.UNKNOWN, Reason.RESPONSE, None
        code = body.get("code") if isinstance(body, dict) else None
        if type(code) is not int:
            return DeliveryStatus.UNKNOWN, Reason.RESPONSE, None
        if code != 0:
            return DeliveryStatus.REJECTED, Reason.BUSINESS, None
        result = body.get("data")
        if not isinstance(result, dict) or result.get("pageId") != self.page:
            return DeliveryStatus.UNKNOWN, Reason.PAGE_MISMATCH, None
        return DeliveryStatus.ACCEPTED, None, None
