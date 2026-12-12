"""Run the eval: each case x each model x N repeats, scored deterministically.

    uv run python -m evals.run --zoho fake --models groq:openai/gpt-oss-120b --repeats 3
    uv run python -m evals.run --zoho live --models groq:openai/gpt-oss-120b --repeats 1
    uv run python -m evals.report evals/results/raw/<run>.jsonl   # writes docs/evaluation.md

Each model is evaluated on its own (no fallback), so numbers describe that model. Runs append
to a JSONL file and resume where they stopped, which matters on free tiers with daily caps.
Backends:
  fake  in-process MCP server over the fake Zoho loaded from recorded fixtures: zero Zoho quota,
        deterministic data, supports failure injection. "Today" is pinned to the seed date.
  live  `iab serve` over stdio against the real org (spends Zoho quota; ~3 calls per case).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml
from mcp import Client, StdioServerParameters

from evals.report import git_sha
from evals.scorers import score
from inventory_agent_bridge.agent.chain import ModelChain
from inventory_agent_bridge.agent.loop import run_agent
from inventory_agent_bridge.agent.providers import ChatClient, ModelRef
from inventory_agent_bridge.cli import server_env
from inventory_agent_bridge.config import load_settings
from inventory_agent_bridge.observability import configure_logging
from inventory_agent_bridge.runtime import new_http_client
from inventory_agent_bridge.surface.server import Toolset, build_server

ROOT = Path(__file__).resolve().parent.parent
CASES = Path(__file__).with_name("cases.yaml")
RAW = Path(__file__).parent / "results" / "raw"
SEED_DATE = date(2026, 12, 12)
IST = ZoneInfo("Asia/Kolkata")


@asynccontextmanager
async def mcp_session(backend: str, case: dict[str, Any]) -> AsyncIterator[Client]:
    if backend == "live":
        params = StdioServerParameters(
            command="uv",
            args=["run", "--quiet", "iab", "serve", "--toolset", case.get("toolset", "read")],
            cwd=ROOT,
            env=server_env(),
        )
        async with Client(params) as client:
            yield client
        return

    from tests.fakes.fake_zoho import Failure
    from tests.support import wired_services

    with tempfile.TemporaryDirectory() as tmp:
        async with wired_services(Path(tmp), with_store=True) as wired:
            if inject := case.get("inject"):
                failure = Failure(inject["status"], {"code": inject.get("code"), "message": "x"})
                wired.fake.fail_next(failure, times=inject.get("times", 1))
            toolset: Toolset = "all" if case.get("toolset") == "all" else "read"
            async with Client(build_server(wired.services, toolset=toolset)) as client:
                yield client


def load_done(path: Path) -> set[tuple[str, str, int]]:
    if not path.exists():
        return set()
    done = set()
    for line in path.read_text().splitlines():
        row = json.loads(line)
        done.add((row["model"], row["case_id"], row["repeat"]))
    return done


async def main_async(args: argparse.Namespace) -> int:
    configure_logging("WARNING")
    for noisy in ("httpx", "mcp", "inventory_agent_bridge"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    spec = yaml.safe_load(CASES.read_text())
    defaults, cases = spec["defaults"], spec["cases"]
    if args.cases:
        wanted = set(args.cases.split(","))
        cases = [c for c in cases if c["id"] in wanted]
    cases = [c for c in cases if args.zoho in c.get("backends", ["fake", "live"])]

    settings = load_settings()
    commit = git_sha()
    run_id = args.run_id or f"{datetime.now(IST):%Y%m%d-%H%M}-{args.zoho}"
    out = RAW / f"{run_id}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    done = load_done(out)
    today = SEED_DATE if args.zoho == "fake" else datetime.now(IST).date()
    models = [ModelRef.parse(m) for m in args.models.split(",")]
    total = len(models) * len(cases) * args.repeats
    print(f"run {run_id}: {len(cases)} cases x {len(models)} models x {args.repeats} = {total}")

    async with new_http_client() as http:
        chat = ChatClient(settings, http)
        for ref in models:
            chain = ModelChain(chat, [ref], max_idle_wait_s=args.max_wait)
            for repeat in range(1, args.repeats + 1):
                for case in cases:
                    key = (str(ref), case["id"], repeat)
                    if key in done:
                        continue
                    paced_before, waited_before = chat.paced_s, chain.waited_s
                    started = time.monotonic()
                    async with mcp_session(args.zoho, case) as mcp:
                        result = await run_agent(
                            case["question"], mcp=mcp, chain=chain, today=today
                        )
                    wait_s = (chat.paced_s - paced_before) + (chain.waited_s - waited_before)
                    verdict = score(
                        case,
                        answer=result.answer,
                        tool_names=[t.name for t in result.tool_calls],
                        tool_outputs=[t.output for t in result.tool_calls],
                        error=result.error,
                        defaults=defaults,
                        tool_args=[t.arguments for t in result.tool_calls],
                    )
                    row = {
                        "run_id": run_id,
                        "commit": commit,
                        "backend": args.zoho,
                        "model": str(ref),
                        "case_id": case["id"],
                        "category": case.get("category", ""),
                        "repeat": repeat,
                        "passed": verdict.passed,
                        "failures": verdict.failures,
                        "pii_leaks": verdict.pii_leaks,
                        "invented_ids": verdict.invented_ids,
                        "answer": result.answer,
                        "tool_calls": [asdict(t) for t in result.tool_calls],
                        "zoho_calls": result.zoho_calls,
                        "llm_calls": result.llm_calls,
                        "prompt_tokens": result.prompt_tokens,
                        "completion_tokens": result.completion_tokens,
                        "latency_s": round(time.monotonic() - started, 2),
                        "provider_wait_s": round(wait_s, 2),
                        "llm_latency_s": round(result.llm_latency_s, 2),
                        "arg_repairs": result.arg_repairs,
                        "error": result.error,
                        "at": datetime.now(IST).isoformat(timespec="seconds"),
                    }
                    with out.open("a") as fh:
                        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                    mark = "PASS" if verdict.passed else "FAIL"
                    detail = "" if verdict.passed else f"  {verdict.failures[:2]}"
                    print(
                        f"  [{mark}] {ref} r{repeat} {case['id']:<28} "
                        f"tools={len(result.tool_calls)} zoho={result.zoho_calls} "
                        f"{row['latency_s']}s{detail}",
                        flush=True,
                    )
    print(f"results: {out.relative_to(ROOT)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--zoho", choices=["fake", "live"], default="fake")
    parser.add_argument("--models", default="groq:openai/gpt-oss-120b")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--cases", help="comma-separated case ids")
    parser.add_argument("--run-id", help="resume / append to this run")
    parser.add_argument("--max-wait", type=float, default=90.0, help="max wait on provider 429s")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
