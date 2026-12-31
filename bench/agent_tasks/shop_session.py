"""Local interactive MCP harness for the packaged synthetic shop only."""

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from mcp import Client

from pseudogate import cli
from pseudogate.demo import DEMO_CONFIGS
from pseudogate.server import build_server

SHOP_SHA = "c7adf63203b9425862588b6c9d969d7da7dad77d32ab96d7d4eb9a31046cb9cd"


def fixture(key):
    source = Path(DEMO_CONFIGS["shop"]).with_name("shop.sql").read_bytes()
    if hashlib.sha256(source).hexdigest() != SHOP_SHA:
        raise ValueError("Review the shop fixture and answer key before continuing.")
    rows = re.findall(r"\((\d+), '([^']+)', '([^']+@[^']+)', (NULL|'[^']+'), '([^']+)'", source.decode())
    labels, private = {}, set()
    for number, name, email, phone, birth in rows:
        for kind, value in (("EMAIL", email), ("PERSON", name)):
            digest = hmac.digest(key.encode(), value.encode(), "sha256").hex()
            labels[kind + "_" + digest[:16]] = int(number)
        private.update((name, email, birth))
        if phone != "NULL":
            private.add(phone.strip("'"))
    if len(labels) != 80:
        raise ValueError("Incomplete synthetic identity mapping.")
    return labels, private


@asynccontextmanager
async def shop():
    if any(name.startswith("PSEUDOGATE_") for name in os.environ):
        raise ValueError("Run in a clean environment without Gateway configuration.")
    key = secrets.token_hex(32)
    labels, private = fixture(key)
    with tempfile.TemporaryDirectory(prefix="shop-mcp-") as folder:
        os.environ["PSEUDOGATE_TOKEN_KEY"] = key
        try:
            args = cli.parse_args(["--demo", "shop"])
            gateway = cli.build_gateway(args, demo_folder=Path(folder))
        finally:
            del os.environ["PSEUDOGATE_TOKEN_KEY"]
        try:
            server = build_server(gateway, demo="shop")
            async with Client(server) as client:
                async def call(name, arguments):
                    result = await client.call_tool(name, arguments)
                    text = result.content[0].text
                    if not result.is_error and result.structured_content["result"] != text:
                        raise ValueError("MCP representations disagree.")
                    if key in text or any(value.casefold() in text.casefold() for value in private):
                        raise ValueError("Protected reply withheld by the fixture check.")
                    return {"ok": not result.is_error, "text": text}

                yield call, labels, server.instructions
        finally:
            cli._close(gateway, drain_workers=True)


async def interactive():
    async with shop() as (call, _, instructions):
        print(json.dumps({"instructions": instructions}), flush=True)
        for line in sys.stdin:
            request = json.loads(line)
            if request == {"close": True}:
                break
            reply = await call(request["tool"], request.get("arguments", {}))
            print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    anyio.run(interactive)
