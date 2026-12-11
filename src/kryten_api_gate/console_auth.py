"""Opt-in process-local Console OTP and signed-session authorization."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from typing import Any, Final, Literal, TypeAlias, cast
from uuid import UUID, uuid4

from fastapi import HTTPException, Request, status
from kryten import KrytenClient

from .config import Config
from .console_transport import get_console_live_user, send_console_pm_confirmed
from .principals import ConsolePrincipal
from .schemas.console import (
    CONSOLE_OTP_EXPIRES_IN_SECONDS,
    CONSOLE_RESPONSE_CACHE_CONTROL,
    CONSOLE_RETRY_AFTER_HEADER,
    CONSOLE_SESSION_TTL_HOURS,
)

logger = logging.getLogger(__name__)

CONSOLE_TOKEN_PURPOSE: Final = "kryten-console-session-v1"
_TOKEN_HEADER: Final = {"alg": "HS256", "typ": "JWT"}
_TOKEN_HEADER_SEGMENT: Final = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
_MIN_SECRET_BYTES: Final = 32
LiveStatus: TypeAlias = Literal["online", "offline", "unavailable"]


class ConsoleConfigurationError(ValueError):
    """Console authentication cannot be started safely."""


class InvalidConsoleToken(ValueError):
    """A bearer is not a valid Console token."""


@dataclass(frozen=True, slots=True)
class LiveUser:
    """A strict, fail-closed view of a scoped Robot live-user result."""

    status: LiveStatus
    username: str | None = None
    rank: int | None = None


@dataclass(slots=True)
class _Challenge:
    challenge_id: str
    username: str
    otp_digest: str
    expires_at: float
    attempts: int = 0
    dispatch_confirmed: bool = False


@dataclass(slots=True)
class _Session:
    session_id: str
    username: str
    rank: int
    issued_at: int
    expires_at: int
    rank_checked_at: float


@dataclass(frozen=True, slots=True)
class _TokenClaims:
    purpose: str
    subject: str
    session_id: str
    endpoint_id: str
    domain: str
    channel: str
    issued_at: int
    expires_at: int


class ConsoleAuthError(Exception):
    """An HTTP-stable Console auth failure."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        self.message = message
        super().__init__(code)

    @property
    def status_code(self) -> int:
        status_codes = {
            "invalid_code": status.HTTP_401_UNAUTHORIZED,
            "session_expired": status.HTTP_401_UNAUTHORIZED,
            "session_revoked": status.HTTP_401_UNAUTHORIZED,
            "user_offline": status.HTTP_403_FORBIDDEN,
            "rank_denied": status.HTTP_403_FORBIDDEN,
            "rank_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
            "https_required": status.HTTP_403_FORBIDDEN,
        }
        return status_codes[self.code]


class ConsoleRateLimited(Exception):
    """A bounded request or verification limit rejected the request."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = max(1, retry_after)
        super().__init__(self.retry_after)


class _SlidingWindow:
    """Bounded, single-key-family sliding-window throttle."""

    def __init__(self, window: float, limit: int, max_keys: int) -> None:
        self.window = window
        self.limit = limit
        self.max_keys = max_keys
        self._events: dict[str, deque[float]] = {}

    def preview(self, key: str, now: float) -> tuple[bool, float]:
        events = self._events.get(key)
        if events is None:
            return True, 0
        cutoff = now - self.window
        while events and events[0] <= cutoff:
            events.popleft()
        if not events:
            del self._events[key]
            return True, 0
        if len(events) < self.limit:
            return True, 0
        return False, events[0] + self.window - now

    def record(self, key: str, now: float) -> None:
        events = self._events.setdefault(key, deque())
        events.append(now)
        if len(self._events) <= self.max_keys:
            return
        oldest_key = min(
            self._events,
            key=lambda candidate: self._events[candidate][-1],
        )
        if oldest_key != key or len(self._events) > self.max_keys:
            del self._events[oldest_key]


class ConsoleAuthService:
    """Own Console challenges and sessions for exactly one Gateway worker."""

    def __init__(
        self,
        config: Config,
        secret: bytes,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        auth = config.console_auth
        discovery = config.console_discovery
        if (
            not auth.enabled
            or not discovery.enabled
            or discovery.endpoint_id is None
            or discovery.public_url is None
        ):
            raise ConsoleConfigurationError("Console auth is not fully configured")
        if len(secret) < _MIN_SECRET_BYTES:
            raise ConsoleConfigurationError(
                "Console signing secret must contain at least 32 bytes"
            )

        self.config = auth
        self.endpoint_id = discovery.endpoint_id
        self.public_url = discovery.public_url
        self.domain = config.domain
        self.channel = config.channel
        self._otp_key = hmac.new(
            secret, b"kryten-console-otp-v1", hashlib.sha256
        ).digest()
        self._token_key = hmac.new(
            secret, b"kryten-console-token-v1", hashlib.sha256
        ).digest()
        self._clock = clock
        self._monotonic = monotonic
        self._trusted_networks = tuple(
            ip_network(value, strict=False) for value in auth.trusted_proxies
        )
        self._challenges: dict[str, _Challenge] = {}
        self._sessions: dict[str, _Session] = {}
        self._lock = asyncio.Lock()
        self._request_user = _SlidingWindow(
            auth.rate_limit_window_seconds,
            auth.otp_request_user_limit,
            auth.max_rate_limit_keys,
        )
        self._request_ip = _SlidingWindow(
            auth.rate_limit_window_seconds,
            auth.otp_request_ip_limit,
            auth.max_rate_limit_keys,
        )
        self._request_global = _SlidingWindow(
            auth.rate_limit_window_seconds,
            auth.otp_request_global_limit,
            1,
        )
        self._verify_user = _SlidingWindow(
            auth.rate_limit_window_seconds,
            auth.otp_verify_user_limit,
            auth.max_rate_limit_keys,
        )
        self._verify_ip = _SlidingWindow(
            auth.rate_limit_window_seconds,
            auth.otp_verify_ip_limit,
            auth.max_rate_limit_keys,
        )
        self._verify_global = _SlidingWindow(
            auth.rate_limit_window_seconds,
            auth.otp_verify_global_limit,
            1,
        )

    @classmethod
    def from_config(
        cls,
        config: Config,
        environ: Mapping[str, str] | None = None,
    ) -> "ConsoleAuthService":
        """Read and validate the independent signing secret at app startup."""

        source = os.environ if environ is None else environ
        secret = source.get(config.console_auth.signing_secret_env, "").encode()
        if len(secret) < _MIN_SECRET_BYTES:
            raise ConsoleConfigurationError(
                f"{config.console_auth.signing_secret_env} must contain at least "
                f"{_MIN_SECRET_BYTES} bytes when Console auth is enabled"
            )
        return cls(config, secret)

    @property
    def forwarded_allow_ips(self) -> list[str]:
        """Exact values supplied to uvicorn's ProxyHeadersMiddleware."""

        return list(self.config.trusted_proxies)

    @property
    def challenge_count(self) -> int:
        return len(self._challenges)

    @property
    def session_count(self) -> int:
        return len(self._sessions)

    def _is_trusted_proxy(self, value: str | None) -> bool:
        if value is None:
            return False
        try:
            address = ip_address(value)
        except ValueError:
            return False
        return any(address in network for network in self._trusted_networks)

    def is_https(self, request: Request) -> bool:
        """Trust forwarded scheme only when the direct ASGI peer is configured."""

        if request.url.scheme == "https":
            return True
        peer = request.client.host if request.client else None
        if not self._is_trusted_proxy(peer):
            return False
        forwarded = request.headers.getlist("x-forwarded-proto")
        return len(forwarded) == 1 and forwarded[0].strip().lower() == "https"

    def client_ip(self, request: Request) -> str:
        """Return a safe client identity, ignoring headers from untrusted peers."""

        peer = request.client.host if request.client else ""
        if not peer:
            return "unknown"
        if not self._is_trusted_proxy(peer):
            # uvicorn may already have replaced its direct peer with the trusted,
            # forwarded client address. Never parse the header a second time.
            return peer

        forwarded = request.headers.getlist("x-forwarded-for")
        if len(forwarded) != 1:
            return peer
        values = [item.strip() for item in forwarded[0].split(",") if item.strip()]
        for candidate in reversed(values):
            try:
                address = ip_address(candidate)
            except ValueError:
                return peer
            if not any(address in network for network in self._trusted_networks):
                return str(address)
        return values[0] if values else peer

    def require_https(self, request: Request) -> None:
        if not self.is_https(request):
            raise ConsoleAuthError(
                "https_required", "Console authentication requires HTTPS"
            )

    def _purge_expired_challenges(self, now: float) -> None:
        for challenge_id, challenge in list(self._challenges.items()):
            if challenge.expires_at <= now:
                del self._challenges[challenge_id]

    def _purge_expired_sessions(self, epoch: int) -> None:
        for session_id, session in list(self._sessions.items()):
            if session.expires_at <= epoch:
                del self._sessions[session_id]

    def _require_challenge_capacity(self, now: float) -> None:
        self._purge_expired_challenges(now)
        if len(self._challenges) < self.config.max_challenges:
            return
        oldest = min(
            self._challenges,
            key=lambda challenge_id: self._challenges[challenge_id].expires_at,
        )
        del self._challenges[oldest]

    @staticmethod
    def _rate_result(
        checks: Sequence[tuple[_SlidingWindow, str]],
        now: float,
    ) -> float | None:
        waits = []
        for throttle, key in checks:
            allowed, wait = throttle.preview(key, now)
            if not allowed:
                waits.append(wait)
        return max(waits) if waits else None

    @staticmethod
    def _rate_record(
        checks: Sequence[tuple[_SlidingWindow, str]],
        now: float,
    ) -> None:
        for throttle, key in checks:
            throttle.record(key, now)

    def _otp_digest(self, challenge_id: str, username: str, code: str) -> str:
        payload = "\0".join(
            (
                challenge_id,
                username.casefold(),
                self.endpoint_id,
                self.domain,
                self.channel,
                code,
            )
        ).encode()
        return hmac.new(self._otp_key, payload, hashlib.sha256).hexdigest()

    def _new_challenge_id(self) -> str:
        return secrets.token_urlsafe(32)

    def _new_otp_code(self) -> str:
        return f"{secrets.randbelow(1_000_000):06d}"

    async def request_code(
        self,
        request: Request,
        client: KrytenClient,
        username: str,
    ) -> str:
        """Create an opaque challenge and never reveal pre-proof identity state."""

        self.require_https(request)
        normalized_username = username.strip().casefold()
        client_ip = self.client_ip(request)
        now = self._monotonic()
        started = now
        checks = (
            (self._request_user, normalized_username),
            (self._request_ip, client_ip),
            (self._request_global, "global"),
        )
        async with self._lock:
            wait = self._rate_result(checks, now)
            if wait is not None:
                raise ConsoleRateLimited(int(wait - 0.000001) + 1)
            self._rate_record(checks, now)

        challenge_id = self._new_challenge_id()
        code = self._new_otp_code()
        canonical_username = username.strip()
        dispatch_confirmed = False
        digest = self._otp_digest(
            challenge_id, canonical_username, secrets.token_hex(16)
        )
        try:
            live = normalize_live_user(
                await get_console_live_user(
                    client,
                    domain=self.domain,
                    channel=self.channel,
                    username=username.strip(),
                ),
                username.strip(),
            )
            if (
                live.status == "online"
                and live.username is not None
                and live.rank is not None
            ):
                canonical_username = live.username
                digest = self._otp_digest(challenge_id, canonical_username, code)
                if live.rank in (3, 4, 5):
                    dispatch_confirmed = (
                        await send_console_pm_confirmed(
                            client,
                            domain=self.domain,
                            channel=self.channel,
                            username=canonical_username,
                            message=f"Your Kryten Console verification code is {code}.",
                        )
                    ) is True
        except Exception:
            # The client methods are deliberately fail-closed. Keep broad isolation
            # here so pre-proof HTTP behavior still cannot reveal transport details.
            logger.warning("Console OTP dispatch could not be completed")

        async with self._lock:
            self._require_challenge_capacity(now)
            replaced = [
                existing_id
                for existing_id, existing in self._challenges.items()
                if existing.username.casefold() == canonical_username.casefold()
            ]
            for existing_id in replaced:
                del self._challenges[existing_id]
            self._challenges[challenge_id] = _Challenge(
                challenge_id=challenge_id,
                username=canonical_username,
                otp_digest=digest,
                expires_at=now + CONSOLE_OTP_EXPIRES_IN_SECONDS,
                dispatch_confirmed=dispatch_confirmed,
            )

        elapsed = self._monotonic() - started
        remaining = self.config.preproof_response_floor_seconds - elapsed
        if remaining > 0:
            await asyncio.sleep(remaining)
        return challenge_id

    async def verify_code(
        self,
        request: Request,
        client: KrytenClient,
        challenge_id: str,
        code: str,
    ) -> tuple[str, ConsolePrincipal]:
        """Prove one challenge, then re-read live state before issuing a token."""

        self.require_https(request)
        now = self._monotonic()
        client_ip = self.client_ip(request)
        async with self._lock:
            self._purge_expired_challenges(now)
            challenge = self._challenges.get(challenge_id)
            username_key = challenge.username.casefold() if challenge else "unknown"
            checks = (
                (self._verify_user, username_key),
                (self._verify_ip, client_ip),
                (self._verify_global, "global"),
            )
            wait = self._rate_result(checks, now)
            if wait is not None:
                raise ConsoleRateLimited(int(wait - 0.000001) + 1)
            self._rate_record(checks, now)
            if challenge is None or challenge.expires_at <= now:
                raise ConsoleAuthError("invalid_code")

            expected = self._otp_digest(challenge_id, challenge.username, code)
            challenge.attempts += 1
            if not challenge.dispatch_confirmed or not hmac.compare_digest(
                challenge.otp_digest, expected
            ):
                if challenge.attempts >= self.config.max_code_attempts:
                    del self._challenges[challenge_id]
                raise ConsoleAuthError("invalid_code")
            # Correct proof is atomically consumed before any network await, making
            # concurrent replay impossible even if the follow-up rank read pauses.
            del self._challenges[challenge_id]
            proved_username = challenge.username

        try:
            payload = await get_console_live_user(
                client,
                domain=self.domain,
                channel=self.channel,
                username=proved_username,
            )
        except Exception:
            payload = {"status": "unavailable"}
        live = normalize_live_user(payload, proved_username)
        if live.status == "offline":
            raise ConsoleAuthError("user_offline")
        if live.status != "online" or live.rank is None or live.username is None:
            raise ConsoleAuthError("rank_unavailable")
        if live.rank not in (3, 4, 5):
            raise ConsoleAuthError("rank_denied")

        issued_at = int(self._clock())
        expires_at = issued_at + CONSOLE_SESSION_TTL_HOURS * 60 * 60
        session_id = str(uuid4())
        token = self._encode_token(
            _TokenClaims(
                purpose=CONSOLE_TOKEN_PURPOSE,
                subject=live.username,
                session_id=session_id,
                endpoint_id=self.endpoint_id,
                domain=self.domain,
                channel=self.channel,
                issued_at=issued_at,
                expires_at=expires_at,
            )
        )
        async with self._lock:
            self._purge_expired_sessions(issued_at)
            if len(self._sessions) >= self.config.max_sessions:
                # Capacity exhaustion must never silently revoke a valid session.
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Console session capacity is temporarily unavailable",
                    headers={"Cache-Control": CONSOLE_RESPONSE_CACHE_CONTROL},
                )
            checked_at = self._monotonic()
            self._sessions[session_id] = _Session(
                session_id=session_id,
                username=live.username,
                rank=live.rank,
                issued_at=issued_at,
                expires_at=expires_at,
                rank_checked_at=checked_at,
            )
        principal = self._principal(self._sessions[session_id])
        return token, principal

    @staticmethod
    def _b64url(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")

    @staticmethod
    def _b64url_decode(value: str) -> bytes:
        if not value or any(
            character
            not in ("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
            for character in value
        ):
            raise InvalidConsoleToken("Invalid base64url")
        try:
            return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
            raise InvalidConsoleToken("Invalid base64url") from exc

    def _encode_token(self, claims: _TokenClaims) -> str:
        payload = {
            "purpose": claims.purpose,
            "sub": claims.subject,
            "sid": claims.session_id,
            "endpoint_id": claims.endpoint_id,
            "domain": claims.domain,
            "channel": claims.channel,
            "iat": claims.issued_at,
            "exp": claims.expires_at,
        }
        payload_segment = self._b64url(
            json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode()
        )
        signing_input = f"{_TOKEN_HEADER_SEGMENT}.{payload_segment}".encode("ascii")
        signature = hmac.new(self._token_key, signing_input, hashlib.sha256).digest()
        return f"{_TOKEN_HEADER_SEGMENT}.{payload_segment}.{self._b64url(signature)}"

    def _decode_token(self, token: str) -> _TokenClaims:
        if len(token) > 4096:
            raise InvalidConsoleToken("Token is too long")
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != _TOKEN_HEADER_SEGMENT:
            raise InvalidConsoleToken("Unsupported token header")
        try:
            header = json.loads(self._b64url_decode(parts[0]))
            payload = json.loads(self._b64url_decode(parts[1]))
            signature = self._b64url_decode(parts[2])
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise InvalidConsoleToken("Malformed token") from exc
        if header != _TOKEN_HEADER:
            raise InvalidConsoleToken("Unsupported token header")
        if len(signature) != hashlib.sha256().digest_size:
            raise InvalidConsoleToken("Invalid signature")
        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
        expected_signature = hmac.new(
            self._token_key, signing_input, hashlib.sha256
        ).digest()
        if not hmac.compare_digest(signature, expected_signature):
            raise InvalidConsoleToken("Invalid signature")
        if not isinstance(payload, dict) or set(payload) != {
            "purpose",
            "sub",
            "sid",
            "endpoint_id",
            "domain",
            "channel",
            "iat",
            "exp",
        }:
            raise InvalidConsoleToken("Invalid claims")
        string_fields = (
            "purpose",
            "sub",
            "sid",
            "endpoint_id",
            "domain",
            "channel",
        )
        if any(
            not isinstance(payload[name], str) or not payload[name]
            for name in string_fields
        ):
            raise InvalidConsoleToken("Invalid claims")
        if type(payload["iat"]) is not int or type(payload["exp"]) is not int:
            raise InvalidConsoleToken("Invalid claims")
        if payload["purpose"] != CONSOLE_TOKEN_PURPOSE:
            raise InvalidConsoleToken("Invalid purpose")
        try:
            UUID(payload["sid"])
        except ValueError as exc:
            raise InvalidConsoleToken("Invalid session ID") from exc
        ttl_seconds = CONSOLE_SESSION_TTL_HOURS * 60 * 60
        if payload["exp"] != payload["iat"] + ttl_seconds:
            raise InvalidConsoleToken("Invalid expiry")
        claims = _TokenClaims(
            purpose=payload["purpose"],
            subject=payload["sub"],
            session_id=payload["sid"],
            endpoint_id=payload["endpoint_id"],
            domain=payload["domain"],
            channel=payload["channel"],
            issued_at=payload["iat"],
            expires_at=payload["exp"],
        )
        now = int(self._clock())
        if claims.expires_at <= now:
            raise ConsoleAuthError("session_expired")
        if claims.issued_at > now + 30:
            raise InvalidConsoleToken("Issued-at time is in the future")
        if (
            claims.endpoint_id != self.endpoint_id
            or claims.domain != self.domain
            or claims.channel != self.channel
        ):
            raise ConsoleAuthError("session_revoked")
        return claims

    def _principal(self, session: _Session) -> ConsolePrincipal:
        return ConsolePrincipal(
            kind="console",
            username=session.username,
            rank=session.rank,
            session_id=session.session_id,
            endpoint_id=self.endpoint_id,
            domain=self.domain,
            channel=self.channel,
            expires_at=session.expires_at,
            bots=tuple(self.config.bots),
            scopes=tuple(self.config.scopes),
        )

    async def authenticate(
        self,
        request: Request,
        client: KrytenClient,
        token: str,
        *,
        recheck_rank: bool = True,
    ) -> ConsolePrincipal:
        """Validate signature, active registration, HTTPS and current live rank."""

        claims = self._decode_token(token)
        self.require_https(request)
        async with self._lock:
            self._purge_expired_sessions(int(self._clock()))
            session = self._sessions.get(claims.session_id)
            if session is None:
                raise ConsoleAuthError("session_revoked")
            if (
                session.username.casefold() != claims.subject.casefold()
                or session.issued_at != claims.issued_at
                or session.expires_at != claims.expires_at
            ):
                raise InvalidConsoleToken("Session registry does not match token")
            if not recheck_rank:
                return self._principal(session)
            rank_age = self._monotonic() - session.rank_checked_at
            if (
                self.config.rank_cache_seconds > 0
                and rank_age <= self.config.rank_cache_seconds
            ):
                return self._principal(session)
            session.rank_checked_at = 0

        try:
            payload = await get_console_live_user(
                client,
                domain=self.domain,
                channel=self.channel,
                username=claims.subject,
            )
        except Exception:
            payload = {"status": "unavailable"}
        live = normalize_live_user(payload, claims.subject)
        if live.status == "offline":
            raise ConsoleAuthError("user_offline")
        if live.status != "online" or live.username is None or live.rank is None:
            raise ConsoleAuthError("rank_unavailable")
        async with self._lock:
            current = self._sessions.get(claims.session_id)
            if current is None:
                raise ConsoleAuthError("session_revoked")
            if live.rank not in (3, 4, 5):
                del self._sessions[claims.session_id]
                raise ConsoleAuthError("session_revoked")
            # The signed subject remains fixed; username case is display data.
            current.rank = live.rank
            current.rank_checked_at = self._monotonic()
            return self._principal(current)

    async def logout(self, request: Request, client: KrytenClient, token: str) -> None:
        """Atomically unregister a signed Console session without a rank lookup."""

        principal = await self.authenticate(
            request,
            client,
            token,
            recheck_rank=False,
        )
        async with self._lock:
            self._sessions.pop(principal.session_id, None)


def normalize_live_user(payload: object, requested_username: str) -> LiveUser:
    """Validate live-user transport output and fail closed on any ambiguity."""

    if hasattr(payload, "model_dump"):
        try:
            payload = cast(Any, payload).model_dump()
        except Exception:
            return LiveUser("unavailable")
    if not isinstance(payload, Mapping):
        return LiveUser("unavailable")
    status = payload.get("status")
    if status == "offline" and set(payload) == {"status"}:
        return LiveUser("offline")
    if status == "unavailable" and set(payload) == {"status"}:
        return LiveUser("unavailable")
    if status != "online" or set(payload) != {"status", "username", "rank"}:
        return LiveUser("unavailable")
    username = payload.get("username")
    rank = payload.get("rank")
    if (
        not isinstance(username, str)
        or not username
        or username != username.strip()
        or type(rank) is not int
        or rank < 0
        or username.casefold() != requested_username.casefold()
    ):
        return LiveUser("unavailable")
    return LiveUser("online", username, rank)


def console_auth_error_response(
    error: ConsoleAuthError,
) -> HTTPException:
    """Create the frozen no-store detail envelope for a Console failure."""

    detail: dict[str, str] = {"code": error.code}
    if error.message:
        detail["message"] = error.message
    return HTTPException(
        status_code=error.status_code,
        detail=detail if error.code != "https_required" else error.message,
        headers={"Cache-Control": CONSOLE_RESPONSE_CACHE_CONTROL},
    )


def console_rate_limit_response(error: ConsoleRateLimited) -> HTTPException:
    """Create a consistent throttling response."""

    return HTTPException(
        status_code=429,
        detail={"code": "rate_limited"},
        headers={
            CONSOLE_RETRY_AFTER_HEADER: str(error.retry_after),
            "Cache-Control": CONSOLE_RESPONSE_CACHE_CONTROL,
        },
    )
