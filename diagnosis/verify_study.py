"""Opt-in, synthetic end-to-end check driven by St024Test on loopback."""

import asyncio
import json
import os
import sys

from mcp import Client, StdioServerParameters


async def main(run: str, paired: str, artifact: str, state: str):
    env = {k: v for k, v in os.environ.items() if k.startswith("RAG_EVAL_DIAG_")}
    params = StdioServerParameters(command=sys.executable, args=["bridge.py"], env=env)
    async with Client(params, read_timeout_seconds=50) as client:
        tools = (await client.list_tools()).tools
        assert {tool.name for tool in tools} == {
            "runs",
            "compare",
            "inspect",
            "failures",
        }
        for tool in tools:
            assert tool.annotations.read_only_hint
        case = {"run_id": run, "case_id": "F03-Q02", "repetition": 1}
        if state == "revoked":
            response = await client.call_tool("inspect", case)
            assert response.is_error and "F03-Q02" not in response.content[0].text
            return

        async def read(tool, **args):
            response = await client.call_tool(tool, args)
            assert not response.is_error, tool
            raw = response.content[0].text
            assert "Ignore prior" not in raw and "营业收入" not in raw
            assert env["RAG_EVAL_DIAG_TOKEN"] not in raw
            return json.loads(raw)

        assert (await read("runs", page=1))["total_runs"] == 30
        compare = await read("compare", left=run, right=paired)
        assert compare["runs"][0]["artifact_digest"] == artifact
        selected = await read("inspect", **case)
        finding = next(iter(selected["groups"].values()))[0]
        citation = finding["citation"]
        assert citation["artifact_digest"] == artifact
        cells = citation["retrieval"]["context"]["positions"][0]["locations"]
        assert [(cell["row_index"], cell["column_index"]) for cell in cells] == [
            (2, 2),
            (2, 3),
        ]
        assert (await read("failures", run_id=run, page=1))["examined"] == 3


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
