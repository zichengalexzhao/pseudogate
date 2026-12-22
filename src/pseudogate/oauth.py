"""Sign-in for `pseudogate serve-http`: access tokens from the team's own identity provider.

pseudogate is an OAuth 2.0 resource server and nothing more. The identity provider signs
people in, lets MCP clients register (dynamic client registration or a Client ID Metadata
Document) and issues JWT access tokens. pseudogate checks each token's signature against
the keys the provider publishes, and its issuer, audience, expiry and subject. It keeps no
client list, password or API key of its own.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

import anyio.to_thread
import jwt
from mcp.server.auth.provider import AccessToken

logger = logging.getLogger("pseudogate")

# Public-key algorithms only. A shared-secret algorithm such as HS256 would let anyone who
# holds the provider's public key, which is published, sign a token.
ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]
LEEWAY_SECONDS = 60  # clock difference allowed between pseudogate and the provider
FETCH_TIMEOUT_SECONDS = 10
KEYS_MAX_AGE_SECONDS = 3600  # fetch the published keys again after this long, so a removed key stops working
KEYS_MIN_REFETCH_SECONDS = 60  # the keys are fetched again at most this often, whatever the reason
NAME_CLAIMS = ("email", "preferred_username", "upn", "name")
CLIENT_ID_CLAIMS = ("client_id", "azp", "cid", "appid")  # RFC 9068, OIDC, Okta, Microsoft Entra ID


class SignInError(Exception):
    """The sign-in settings are wrong or the identity provider cannot be reached at startup."""


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url: str, name: str) -> None:
    """An https URL, or http on this machine only, with no user name, query or fragment."""
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise SignInError(f"{name} must be a full URL such as https://example.com, not {url!r}")
    if parts.scheme == "http" and not is_loopback(parts.hostname):
        raise SignInError(f"{name} must use https; http is accepted only for 127.0.0.1 and localhost")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise SignInError(f"{name} must not hold a user name, password, query or fragment")


def fetch_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
        data = json.loads(response.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def discovery_urls(issuer: str) -> list[str]:
    """OpenID Connect discovery, then OAuth authorization server metadata (RFC 8414 section 3.1)."""
    parts = urlsplit(issuer)
    origin = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    return [
        f"{issuer.rstrip('/')}/.well-known/openid-configuration",
        f"{origin}/.well-known/oauth-authorization-server{path}",
    ]


def discover(issuer: str, fetch: Callable[[str], dict] = fetch_json) -> dict:
    """The provider's metadata, which must name the same issuer and a key set URL."""
    check_url(issuer, "--issuer")
    failures = []
    for url in discovery_urls(issuer):
        try:
            metadata = fetch(url)
        except (OSError, ValueError) as error:
            failures.append(f"{url}: {_why(error)}")
            continue
        if metadata.get("issuer") != issuer:
            # Clients compare issuers as exact strings (RFC 8414 section 3.3), so a missing or
            # extra trailing slash breaks their sign-in too.
            raise SignInError(
                f"the identity provider at {url} calls itself {metadata.get('issuer')!r}; pass exactly that as --issuer"
            )
        jwks_uri = metadata.get("jwks_uri")
        if not isinstance(jwks_uri, str):
            raise SignInError(f"the identity provider's metadata at {url} names no jwks_uri, so its tokens cannot be checked")
        check_url(jwks_uri, "the identity provider's jwks_uri")
        return metadata
    raise SignInError("could not read the identity provider's metadata: " + "; ".join(failures))


def _why(error: Exception) -> str:
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code}"
    if isinstance(error, urllib.error.URLError):
        return str(error.reason)
    return type(error).__name__


class Keys:
    """The provider's published signing keys, fetched again when they are old or a token names a new one."""

    def __init__(self, url: str, fetch: Callable[[str], dict] = fetch_json):
        self.url = url
        self._fetch = fetch
        self._lock = threading.Lock()
        self._keys: dict[str | None, jwt.PyJWK] = {}
        self._fetched = float("-inf")  # when the keys were last read
        self._tried = float("-inf")  # when a read was last attempted, read or not
        self.load()

    def load(self) -> None:
        self._tried = time.monotonic()
        try:
            data = self._fetch(self.url)
            keys = {}
            for entry in data.get("keys", []):
                # A shared-secret key ("oct") never belongs in a published key set.
                if not isinstance(entry, dict) or entry.get("use", "sig") != "sig" or entry.get("kty") == "oct":
                    continue
                try:
                    key = jwt.PyJWK(entry)
                except jwt.PyJWTError:
                    continue  # a key type or curve PyJWT cannot use
                keys[key.key_id] = key
        except (OSError, ValueError, AttributeError) as error:
            raise SignInError(f"could not read the identity provider's keys at {self.url}: {_why(error)}") from None
        if not keys:
            raise SignInError(f"the identity provider publishes no signing key at {self.url}")
        self._keys = keys
        self._fetched = time.monotonic()

    def find(self, key_id: str | None) -> jwt.PyJWK | None:
        with self._lock:
            now = time.monotonic()
            known = key_id in self._keys or (key_id is None and len(self._keys) == 1)
            old = now - self._fetched > KEYS_MAX_AGE_SECONDS
            # A failed read counts as a try too. While the provider is down or slow, a fetch, which
            # holds the lock for up to FETCH_TIMEOUT_SECONDS, then happens at most once a minute
            # rather than for every request, requests naming a made-up key id included.
            if (old or not known) and now - self._tried > KEYS_MIN_REFETCH_SECONDS:
                try:
                    self.load()
                except SignInError as error:
                    logger.warning("%s; still using the keys read earlier", error)
            if key_id is None and len(self._keys) == 1:
                return next(iter(self._keys.values()))
            return self._keys.get(key_id)


@dataclass(frozen=True)
class SignIn:
    """What `serve-http` checks tokens against."""

    issuer: str
    public_url: str  # the URL people enter in their MCP client, ending in /mcp
    audience: str  # the `aud` a token must carry; the public URL unless the provider uses another
    scopes: tuple[str, ...] = ()  # scopes every token must carry


class TokenChecker:
    """An MCP SDK token verifier for JWT access tokens (RFC 9068)."""

    def __init__(self, sign_in: SignIn, keys: Keys):
        self.sign_in = sign_in
        self.keys = keys

    async def verify_token(self, token: str) -> AccessToken | None:
        # Fetching keys blocks, so it runs off the event loop.
        return await anyio.to_thread.run_sync(self.check, token)

    def check(self, token: str) -> AccessToken | None:
        """The token's details when it is valid, else None. A refusal is logged by reason, never with the token."""
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") not in ALGORITHMS:
                raise jwt.InvalidAlgorithmError(header.get("alg"))
            key = self.keys.find(header.get("kid"))
            if key is None:
                logger.info("refused an access token reason=unknown-key")
                return None
            claims = jwt.decode(
                token,
                key.key,
                algorithms=ALGORITHMS,
                audience=self.sign_in.audience,
                issuer=self.sign_in.issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as error:
            logger.info("refused an access token reason=%s", _reason(error))
            return None
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            logger.info("refused an access token reason=no-subject")
            return None
        return AccessToken(
            token=token,
            client_id=_first_string(claims, CLIENT_ID_CLAIMS) or "unknown",
            scopes=_scopes(claims),
            expires_at=int(claims["exp"]),
            resource=self.sign_in.audience,
            subject=claims["sub"],
            claims=claims,
        )


def caller(token: AccessToken) -> dict:
    """Who signed in, for the audit log: the token's subject, a readable name and the OAuth client."""
    claims = token.claims or {}
    return {"subject": token.subject, "name": _first_string(claims, NAME_CLAIMS), "client_id": token.client_id}


def _first_string(claims: dict, names: tuple[str, ...]) -> str | None:
    for name in names:
        value = claims.get(name)
        if isinstance(value, str) and value:
            return value
    return None


def _scopes(claims: dict) -> list[str]:
    # `scope` is a space-separated string (RFC 9068); Microsoft Entra ID sends `scp`, a string or a list.
    value = claims.get("scope", claims.get("scp", ""))
    if isinstance(value, str):
        return value.split()
    if isinstance(value, list):
        return [str(item) for item in value]
    return []


def _reason(error: jwt.PyJWTError) -> str:
    for kind, reason in (
        (jwt.ExpiredSignatureError, "expired"),
        (jwt.ImmatureSignatureError, "not-yet-valid"),
        (jwt.InvalidAudienceError, "wrong-audience"),
        (jwt.InvalidIssuerError, "wrong-issuer"),
        (jwt.MissingRequiredClaimError, "missing-claim"),
        (jwt.InvalidSignatureError, "bad-signature"),
        (jwt.InvalidAlgorithmError, "algorithm"),
        (jwt.DecodeError, "malformed"),
    ):
        if isinstance(error, kind):
            return reason
    return "invalid"
