"""Export compact, reviewable results from the small grep comparison."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raw = json.loads(args.input.read_text(encoding="utf-8-sig"))
    records, rows = [], []
    for run in raw["runs"]:
        summary = {"mode": run["mode"], "model": run["model"], "success": run["success"],
                   "condition_respected": run["condition_respected"], "usage": run["usage"],
                   "native_calls": {key: run["fixture_stats"][key] for key in ("log_calls", "service_calls")},
                   "turns": [], "catalogue_verified": run["catalogue_audit"]["status"] == "verified",
                   "model_received_all_five_tool_definitions": run["catalogue_audit"]["observed_tool_count"] == 5,
                   "source_sha256": hashlib.sha256((args.input.parent / run["mode"] / "result.json").read_bytes()).hexdigest()}
        for turn in run["turns"]:
            value = {key: turn[key] for key in ("turn", "kind", "answer_correct", "answer", "expected",
                     "first_input_tokens", "measured_usage", "measured_cumulative_usage", "tool_statistics", "elapsed_ms")}
            value["model_responses"] = sum(not completion["duplicate"] for completion in turn["completions"])
            value["compactions"] = len(turn["compactions"])
            summary["turns"].append(value)
            rows.append({"mode": run["mode"], "turn": turn["turn"], "kind": turn["kind"],
                         "correct": turn["answer_correct"], "first_input_tokens": turn["first_input_tokens"],
                         **{f"turn_{key}": val for key, val in turn["measured_usage"].items()},
                         **{f"cumulative_{key}": val for key, val in turn["measured_cumulative_usage"].items()},
                         "tool_output_bytes": turn["tool_statistics"]["output_utf8_bytes"],
                         "tool_calls": turn["tool_statistics"]["calls"],
                         "resource_reads": turn["tool_statistics"]["by_tool"].get("cy_resources_read", 0),
                         "model_responses": value["model_responses"]})
        summary["all_tool_output_bytes"] = sum(t["tool_statistics"]["output_utf8_bytes"] for t in run["turns"])
        summary["all_tool_calls"] = sum(t["tool_statistics"]["calls"] for t in run["turns"])
        summary["resource_reads"] = sum(t["tool_statistics"]["by_tool"].get("cy_resources_read", 0) for t in run["turns"])
        records.append(summary)
    probes = raw["probes"]
    probes["dataset"].pop("endpoint", None)
    report = {"schema_version": 1, "started_utc": raw["started_utc"], "finished_utc": raw["finished_utc"],
              "protocol": raw["protocol"], "success": raw["success"], "runs": records, "probes": probes,
              "usage_source": "rawResponse/completed.usage; unique (threadId,responseId); input+output, cached input included",
              "limitations": ["One conversation per condition; no confidence interval or monetary claim.",
                              "Retrieval mode is prescribed; this does not evaluate autonomous choice of grep.",
                              "Same five SDK tools plus common native scaffolding; initial context is not SDK-only cost.",
                              "Different prompts and native cache hits affect token totals; same two task datasets.",
                              "JSON probe checks value presence, not a universal proof of preserved record relationships."]}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.with_suffix(".json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with args.output.with_suffix(".csv").open("w", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(json.dumps([{key: run[key] for key in ("mode", "success", "usage", "all_tool_output_bytes", "all_tool_calls", "resource_reads")} for run in records]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
