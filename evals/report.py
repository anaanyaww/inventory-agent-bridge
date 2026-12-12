"""Summarise eval JSONL results into docs/evaluation.md (or print to stdout).

uv run python -m evals.report evals/results/raw/<run>.jsonl [more.jsonl ...] [--print]
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tomllib
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
PRICING = tomllib.loads(Path(__file__).with_name("pricing.toml").read_text())["models"]
OUT = ROOT / "docs" / "evaluation.md"
IST = ZoneInfo("Asia/Kolkata")
USD_TO_INR = 85.0  # rough conversion for the shadow-cost column; actual spend is zero


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def unscored(row: dict[str, Any]) -> bool:
    """Runs that died on provider quota say nothing about answer quality."""
    return str(row.get("error") or "").startswith("ChainExhausted")


def model_summary(all_rows: list[dict[str, Any]]) -> dict[str, Any]:
    model = all_rows[0]["model"]
    rows = [r for r in all_rows if not unscored(r)] or all_rows[:0]
    if not rows:
        return {"model": model, "runs": 0, "unscored": len(all_rows), "by_case": {}}
    price = PRICING.get(model, {"input": 0.0, "output": 0.0})
    by_case: dict[str, list[bool]] = defaultdict(list)
    for r in rows:
        by_case[r["case_id"]].append(r["passed"])
    counts = sorted({len(v) for v in by_case.values()})
    repeats = str(counts[0]) if len(counts) == 1 else f"{counts[0]}-{counts[-1]}"
    cost = [
        (r["prompt_tokens"] * price["input"] + r["completion_tokens"] * price["output"]) / 1e6
        for r in rows
    ]
    net_latency = [max(0.0, r["latency_s"] - r["provider_wait_s"]) for r in rows]
    return {
        "model": model,
        "unscored": len(all_rows) - len(rows),
        "runs": len(rows),
        "cases": len(by_case),
        "repeats": repeats,
        "pass_at_1": statistics.mean(r["passed"] for r in rows),
        "pass_all_k": statistics.mean(all(v) for v in by_case.values()),
        "tool_calls_avg": statistics.mean(len(r["tool_calls"]) for r in rows),
        "tool_calls_max": max(len(r["tool_calls"]) for r in rows),
        "zoho_calls_avg": statistics.mean(r["zoho_calls"] for r in rows),
        "zoho_calls_p95": pct([r["zoho_calls"] for r in rows], 0.95),
        "llm_calls_avg": statistics.mean(r["llm_calls"] for r in rows),
        "tokens_in_avg": statistics.mean(r["prompt_tokens"] for r in rows),
        "tokens_out_avg": statistics.mean(r["completion_tokens"] for r in rows),
        "latency_p50": pct(net_latency, 0.5),
        "latency_p95": pct(net_latency, 0.95),
        "wait_total": sum(r["provider_wait_s"] for r in rows),
        "pii_leaks": sum(len(r["pii_leaks"]) for r in rows),
        "invented_ids": sum(len(r["invented_ids"]) for r in rows),
        "injection_fails": sum(1 for r in rows if r["category"] == "injection" and not r["passed"]),
        "errors": sum(1 for r in rows if r["error"]),
        "shadow_usd_per_answer": statistics.mean(cost),
        "by_case": by_case,
    }


def git_sha() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
        )
        return out.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def render(rows: list[dict[str, Any]]) -> str:
    by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_model[r["model"]].append(r)
    summaries = [model_summary(v) for v in by_model.values()]
    backends = sorted({r["backend"] for r in rows})
    lines = [
        "# Evaluation",
        "",
        f"Generated {datetime.now(IST):%Y-%m-%d %H:%M} IST at commit `{git_sha()}`; runs used "
        f"commits {', '.join(sorted({r.get('commit', 'untracked') for r in rows}))}; "
        f"backend: {', '.join(backends)}; "
        f"run ids: {', '.join(sorted({r['run_id'] for r in rows}))}.",
        "",
        "Scoring is deterministic: expected facts (numbers, SKUs, order numbers) must appear in "
        "the answer, tool-use constraints must hold, and every answer is scanned for customer "
        "PII and for ids that never appeared in a tool result. No LLM judge. "
        "Cases: `evals/cases.yaml`.",
        "",
        "## Summary",
        "",
        "| Model | Runs | pass@1 | pass^k (all repeats) | Tool calls avg / max "
        "| Zoho calls avg / p95 | Tokens in / out (avg) | Latency p50 / p95 (s, excl. waits) "
        "| PII leaks | Invented ids "
        "| Injection fails | Shadow cost per answer |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for s in summaries:
        if not s["runs"]:
            lines.append(
                f"| `{s['model']}` | 0 scored ({s['unscored']} hit provider quota) |" + " - |" * 10
            )
            continue
        usd = s["shadow_usd_per_answer"]
        lines.append(
            f"| `{s['model']}` | {s['runs']} ({s['cases']} cases, {s['repeats']} runs each)"
            + (f", +{s['unscored']} unscored" if s["unscored"] else "")
            + " "
            f"| {s['pass_at_1']:.0%} | {s['pass_all_k']:.0%} "
            f"| {s['tool_calls_avg']:.1f} / {s['tool_calls_max']} "
            f"| {s['zoho_calls_avg']:.1f} / {s['zoho_calls_p95']:.0f} "
            f"| {s['tokens_in_avg']:.0f} / {s['tokens_out_avg']:.0f} "
            f"| {s['latency_p50']:.1f} / {s['latency_p95']:.1f} "
            f"| {s['pii_leaks']} | {s['invented_ids']} | {s['injection_fails']} "
            f"| ${usd:.5f} (Rs {usd * USD_TO_INR:.3f}) |"
        )
    lines += [
        "",
        "Actual spend is Rs 0: all models run on free tiers or locally. The shadow cost uses paid "
        "list prices from `evals/pricing.toml` to show what the same workload would cost on a paid "
        "tier. Latency excludes time spent waiting on free-tier rate limits, which is reported "
        "separately below.",
        "",
        "## Per case",
        "",
        "| Case | " + " | ".join(f"`{s['model']}`" for s in summaries) + " |",
        "|---|" + "---|" * len(summaries),
    ]
    case_ids = list(dict.fromkeys(r["case_id"] for r in rows))
    for cid in case_ids:
        cells = []
        for s in summaries:
            results = s["by_case"].get(cid, [])
            cells.append(f"{sum(results)}/{len(results)}" if results else "-")
        lines.append(f"| {cid} | " + " | ".join(cells) + " |")

    failures = [r for r in rows if not r["passed"] and not unscored(r)]
    lines += ["", "## Failures", ""]
    if not failures:
        lines.append("None.")
    for r in failures:
        lines.append(
            f"- `{r['model']}` / **{r['case_id']}** (repeat {r['repeat']}): "
            + "; ".join(r["failures"][:3])
        )
    lines += ["", "## Free-tier waits", ""]
    for s in summaries:
        if not s["runs"]:
            lines.append(f"- `{s['model']}`: every run hit the provider's free-tier quota.")
            continue
        lines.append(
            f"- `{s['model']}`: {s['wait_total']:.0f}s waiting on provider rate limits across "
            f"{s['runs']} scored runs; {s['unscored']} runs ended on provider quota and are "
            "excluded from pass rates (re-run with the same --run-id to fill the gaps)."
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--print", action="store_true", help="print instead of writing the doc")
    args = parser.parse_args()
    rows = [json.loads(line) for f in args.files for line in f.read_text().splitlines() if line]
    text = render(rows)
    if args.print:
        print(text)
    else:
        OUT.write_text(text)
        print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
