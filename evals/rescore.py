"""Re-score stored eval results with the current scorers (no LLM or Zoho calls).

    uv run python -m evals.rescore evals/results/raw/<run>.jsonl

Useful after fixing a scorer: the answers and tool outputs are in the JSONL already.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

from evals.run import CASES
from evals.scorers import score


def main() -> int:
    spec = yaml.safe_load(CASES.read_text())
    cases = {c["id"]: c for c in spec["cases"]}
    for name in sys.argv[1:]:
        path = Path(name)
        rows = [json.loads(line) for line in path.read_text().splitlines() if line]
        changed = 0
        for row in rows:
            calls = row["tool_calls"]
            if calls and "output" not in calls[0]:
                continue  # older rows without stored evidence cannot be re-scored
            verdict = score(
                cases[row["case_id"]],
                answer=row["answer"],
                tool_names=[c["name"] for c in calls],
                tool_outputs=[c["output"] for c in calls],
                error=row["error"],
                defaults=spec["defaults"],
                tool_args=[c.get("arguments", {}) for c in calls],
            )
            if verdict.passed != row["passed"]:
                changed += 1
            row.update(
                passed=verdict.passed,
                failures=verdict.failures,
                pii_leaks=verdict.pii_leaks,
                invented_ids=verdict.invented_ids,
            )
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
        print(f"{path.name}: {len(rows)} rows, {changed} verdicts changed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
