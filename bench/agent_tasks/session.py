"""Run one synthetic MCP conversation. Keep the journal on the trusted side."""
import json
import sys
import time
from pathlib import Path

import anyio

from .run import CASES, TOOLS, prompt
from .shop_session import shop


async def run(session, directory):
    turns = [case for case in CASES if case["session"] == session]
    if not turns:
        raise ValueError("Unknown session")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / f"{session}.jsonl").open("x", encoding="utf-8") as journal:
        def record(**data):
            print(json.dumps(data), file=journal, flush=True)

        async with shop() as (call, labels, instructions):
            print(json.dumps({"instructions": instructions}), flush=True)
            record(session=session, instructions=instructions)
            for case in turns:
                print(json.dumps(prompt(case)), flush=True)
                start = time.monotonic()
                for line in sys.stdin:
                    try:
                        request = json.loads(line)
                        if not isinstance(request, dict):
                            raise ValueError
                        if set(request) == {"answer"}:
                            answer = request["answer"]
                            record(id=case["id"], answer=answer, elapsed_ms=round((time.monotonic()-start)*1000))
                            break
                        tool = request["tool"]
                        args = request.get("arguments", {})
                        if tool not in TOOLS or not isinstance(args, dict):
                            raise ValueError
                    except (KeyError, TypeError, ValueError):
                        print('{"error":"Send one tool request or answer per line."}', flush=True)
                        continue
                    result = await call(tool, args)
                    record(id=case["id"], tool=tool, arguments=args, result=result)
                    print(json.dumps(result), flush=True)
                else:
                    raise EOFError("No answer for the active turn")
            if session == 25:
                check = await call("run_query", {"sql": "SELECT COUNT(*) FROM orders WHERE id = 1000"})
                record(unchanged=check["ok"] and "| 1 |" in check["text"])
            if session in (12, 16):
                record(labels=labels)
        record(closed=True)
    print('{"complete":true}', flush=True)


if __name__ == "__main__":
    anyio.run(run, int(sys.argv[1]), Path(sys.argv[2]))
