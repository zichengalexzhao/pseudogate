"""Start an image over stdio with --demo and run one MCP initialize and tools/list exchange.

Usage: python scripts/docker_smoke.py IMAGE. Exits non-zero unless the server answers both
requests and lists the four tools.
"""
import json
import subprocess
import sys

TOOLS = {"schema", "list_tables", "describe_table", "run_query"}


def exchange(image: str) -> set[str]:
    process = subprocess.Popen(
        ["docker", "run", "-i", "--rm", image, "--demo"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "docker-smoke", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    try:
        for message in messages:
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
        answers: dict[int, dict] = {}
        while len(answers) < 2:
            line = process.stdout.readline()
            if not line:
                raise SystemExit("the image closed stdout before answering both requests")
            reply = json.loads(line)
            if "id" in reply:
                answers[reply["id"]] = reply
    finally:
        process.kill()
        process.wait()
    for number, answer in answers.items():
        if "error" in answer:
            raise SystemExit(f"request {number} failed: {answer['error']}")
    return {tool["name"] for tool in answers[2]["result"]["tools"]}


if __name__ == "__main__":
    names = exchange(sys.argv[1])
    if not TOOLS <= names:
        raise SystemExit(f"tools/list is missing {sorted(TOOLS - names)}; got {sorted(names)}")
    print("ok:", ", ".join(sorted(names)))
