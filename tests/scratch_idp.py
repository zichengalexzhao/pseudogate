"""A scratch OAuth identity provider for the serve-http tests, with one made-up user.

It does for an MCP client what a team's identity provider does, and nothing more: it
publishes its metadata and a signing key, registers clients by dynamic client
registration (RFC 7591) or takes a Client ID Metadata Document URL as a client_id, signs
its one user in without a password, and issues RS256 JWT access tokens for the resource
the client asks for (RFC 8707), with PKCE S256 required. Its key is made at startup and
lives in memory only.

A real provider fetches a Client ID Metadata Document from its URL; this one looks the
URL up in ``documents``. Run it alone with ``python tests/scratch_idp.py --port 9000``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode

import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

USER = {"sub": "scratch-user-0001", "email": "ada.lovelace@example.test", "name": "Ada Lovelace"}
KEY_ID = "scratch-key-1"
TOKEN_SECONDS = 300


def new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@dataclass
class ScratchIdP:
    issuer: str
    documents: dict[str, dict] = field(default_factory=dict)  # Client ID Metadata Documents by URL
    key: rsa.RSAPrivateKey = field(default_factory=new_key)
    clients: dict[str, dict] = field(default_factory=dict)  # registered clients by client_id
    codes: dict[str, dict] = field(default_factory=dict)
    issued: list[dict] = field(default_factory=list)  # the claims of every access token issued

    def metadata(self) -> dict:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "registration_endpoint": f"{self.issuer}/register",
            "jwks_uri": f"{self.issuer}/jwks",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "client_id_metadata_document_supported": True,
            "authorization_response_iss_parameter_supported": True,
        }

    def jwks(self) -> dict:
        public = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        return {"keys": [{**public, "kid": KEY_ID, "use": "sig", "alg": "RS256"}]}

    def claims(self, client_id: str, audience: str, scope: str, **changes) -> dict:
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "sub": USER["sub"],
            "aud": audience,
            "client_id": client_id,
            "scope": scope,
            "email": USER["email"],
            "name": USER["name"],
            "iat": now,
            "exp": now + TOKEN_SECONDS,
        }
        claims.update(changes)
        return {name: value for name, value in claims.items() if value is not None}

    def sign(self, claims: dict, key: rsa.RSAPrivateKey | None = None) -> str:
        return jwt.encode(claims, key or self.key, algorithm="RS256", headers={"kid": KEY_ID})

    def client(self, client_id: str) -> dict | None:
        if client_id in self.clients:
            return self.clients[client_id]
        document = self.documents.get(client_id)
        if document is not None and document.get("client_id") == client_id:
            return document
        return None

    def app(self) -> Starlette:
        async def metadata(request: Request):
            return JSONResponse(self.metadata())

        async def jwks(request: Request):
            return JSONResponse(self.jwks())

        async def register(request: Request):
            body = await request.json()
            if not body.get("redirect_uris"):
                return _error("invalid_redirect_uri")
            client_id = f"dcr-{secrets.token_hex(8)}"
            self.clients[client_id] = {**body, "client_id": client_id, "token_endpoint_auth_method": "none"}
            return JSONResponse(self.clients[client_id], status_code=201)

        async def authorize(request: Request):
            params = request.query_params
            client = self.client(params.get("client_id", ""))
            if client is None:
                return _error("invalid_client")
            if params.get("redirect_uri") not in client.get("redirect_uris", []):
                return _error("invalid_request", "redirect_uri is not registered")
            if params.get("response_type") != "code" or params.get("code_challenge_method") != "S256":
                return _error("invalid_request", "only the code flow with PKCE S256")
            if not params.get("code_challenge") or not params.get("resource"):
                return _error("invalid_request", "code_challenge and resource are required")
            code = secrets.token_urlsafe(24)
            self.codes[code] = {
                "client_id": params["client_id"],
                "redirect_uri": params["redirect_uri"],
                "challenge": params["code_challenge"],
                "resource": params["resource"],
                "scope": params.get("scope", ""),
            }
            query = {"code": code, "iss": self.issuer}
            if params.get("state"):
                query["state"] = params["state"]
            return RedirectResponse(f"{params['redirect_uri']}?{urlencode(query)}", status_code=302)

        async def token(request: Request):
            form = await request.form()
            grant = self.codes.pop(str(form.get("code", "")), None)
            if form.get("grant_type") != "authorization_code" or grant is None:
                return _error("invalid_grant")
            if form.get("client_id") != grant["client_id"] or form.get("redirect_uri") != grant["redirect_uri"]:
                return _error("invalid_grant")
            verifier = str(form.get("code_verifier", ""))
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if challenge != grant["challenge"]:
                return _error("invalid_grant", "PKCE check failed")
            claims = self.claims(grant["client_id"], grant["resource"], grant["scope"])
            self.issued.append(claims)
            return JSONResponse(
                {"access_token": self.sign(claims), "token_type": "Bearer", "expires_in": TOKEN_SECONDS, "scope": grant["scope"]},
                headers={"Cache-Control": "no-store"},
            )

        return Starlette(
            routes=[
                Route("/.well-known/openid-configuration", metadata),
                Route("/.well-known/oauth-authorization-server", metadata),
                Route("/jwks", jwks),
                Route("/register", register, methods=["POST"]),
                Route("/authorize", authorize),
                Route("/token", token, methods=["POST"]),
            ]
        )


def _error(code: str, description: str | None = None) -> JSONResponse:
    body = {"error": code}
    if description:
        body["error_description"] = description
    return JSONResponse(body, status_code=400)


class Running:
    """An ASGI app served on a loopback port in a background thread."""

    def __init__(self, app, sock: socket.socket):
        self.port = sock.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [sock]}, daemon=True)
        self.thread.start()
        while not self.server.started:
            if not self.thread.is_alive():
                raise RuntimeError("the scratch identity provider did not start")
            time.sleep(0.01)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


def loopback_socket(port: int = 0) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    return sock


def start(documents: dict[str, dict] | None = None, port: int = 0) -> tuple[ScratchIdP, Running]:
    sock = loopback_socket(port)
    idp = ScratchIdP(f"http://127.0.0.1:{sock.getsockname()[1]}", documents or {})
    return idp, Running(idp.app(), sock)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the scratch identity provider on 127.0.0.1.")
    parser.add_argument("--port", type=int, default=9000)
    port = parser.parse_args().port
    idp, running = start(port=port)
    print(f"scratch identity provider at {idp.issuer}, user {USER['email']}", flush=True)
    try:
        running.thread.join()
    except KeyboardInterrupt:
        running.stop()
