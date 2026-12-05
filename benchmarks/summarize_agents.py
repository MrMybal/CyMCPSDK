"""Validate, summarize and export the measured fresh-agent campaign."""
import argparse
import hashlib
import json
from pathlib import Path
import statistics


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def mean(values):
    return round(statistics.mean(values), 3) if values else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign", type=Path)
    parser.add_argument("--json", type=Path, required=True)
    args = parser.parse_args()
    manifest = load(args.campaign / "manifest.json")
    rows = load(args.campaign / "results.json")
    if not manifest.get("finished_utc"):
        raise ValueError("Campaign is still running")
    assert manifest["all_threads_unique"] and manifest["run_count"] == len(rows)
    groups, runs = [], []
    for row in rows:
        audit = row["mcp"]
        wire = audit["mcp"]
        total = wire["total"]
        phases = wire["phases"]
        for field in ("requests", "responses", "request_json_bytes", "response_json_bytes", "errors"):
            assert total[field] == sum(phase[field] for phase in phases.values()), (row["run"], field)
            assert total[field] == sum(method[field] for method in wire["by_method"].values()), (row["run"], field)
        usage = row["usage"]
        metrics = {
            "run": row["run"], "task": row["task"], "mode": row["mode"], "repeat": row["repeat"],
            "success": row["success"], "answer": row.get("answer"), "expected": row["expected"],
            "thread_fingerprints": [hashlib.sha256(thread.encode()).hexdigest()
                                    for thread in row.get("thread_ids", [])], "usage": usage,
            "uncached_input_tokens": usage["input_tokens"] - usage.get("cached_input_tokens", 0) if usage else None,
            "agent_elapsed_ms": row["agent_elapsed_ms"], "used_code_mode": row.get("used_code_mode", False),
            "mcp_requests": total["requests"], "mcp_errors": total["errors"],
            "tool_calls": sum(counter["requests"] for counter in wire["by_tool"].values()),
            "request_json_bytes": total["request_json_bytes"], "response_json_bytes": total["response_json_bytes"],
            "total_json_bytes": total["request_json_bytes"] + total["response_json_bytes"],
            "bootstrap_json_bytes": sum(phases["bootstrap"][f] for f in ("request_json_bytes", "response_json_bytes")),
            "business_json_bytes": sum(phases["business"][f] for f in ("request_json_bytes", "response_json_bytes")),
            "native_calls": audit["native_registry"]["calls"],
            "mutation_attempts": audit["selection"]["mutation_attempts"],
            "mutation_count": audit["selection"]["mutation_count"],
            "tool_names": {name: counter["requests"] for name, counter in wire["by_tool"].items()},
            "unexpected_tools": row.get("unexpected_tools", []),
            "errors": row.get("agent_errors", []), "timeout": row.get("timeout", False),
            "dataset_sha256": audit["dataset"]["inventory_sha256"],
        }
        runs.append(metrics)
    assert len({row["dataset_sha256"] for row in runs}) == 1, "Data must be identical across conditions"
    for task in ("simple", "complex"):
        for mode in ("direct", "gateway", "code", "code_required"):
            subset = [row for row in runs if row["task"] == task and row["mode"] == mode]
            if not subset:
                continue
            measured = [row for row in subset if row["usage"] is not None]
            group = {"task": task, "mode": mode, "runs": len(subset),
                     "successes": sum(row["success"] for row in subset),
                     "code_mode_used": sum(row["used_code_mode"] for row in subset),
                     "runs_with_usage": len(measured)}
            for key in ("agent_elapsed_ms", "mcp_requests", "tool_calls", "native_calls", "request_json_bytes",
                        "response_json_bytes", "total_json_bytes", "bootstrap_json_bytes", "business_json_bytes"):
                group[key + "_mean"] = mean([row[key] for row in subset])
                group[key + "_min"] = min(row[key] for row in subset)
                group[key + "_max"] = max(row[key] for row in subset)
            for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
                group[key + "_mean"] = mean([row["usage"].get(key, 0) for row in measured])
            group["uncached_input_tokens_mean"] = mean([row["uncached_input_tokens"] for row in measured])
            groups.append(group)
    source_files = [Path("benchmarks/agent_mcp_fixture.cpp"), Path("benchmarks/run_agents.py"),
                    Path("src/code_mode.cpp"), Path("src/resources.cpp"), Path("src/mcp.cpp")]
    summary = {"schema_version": 1, "manifest": manifest,
               "source_sha256": {str(path).replace("\\", "/"): hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in source_files},
               "groups": groups, "runs": sorted(runs, key=lambda row: row["run"])}
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("task/mode | success | code used | input | cached | uncached | output | MCP JSON bytes | calls | seconds")
    for group in groups:
        print(f"{group['task']}/{group['mode']} | {group['successes']}/{group['runs']} | "
              f"{group['code_mode_used']}/{group['runs']} | {group['input_tokens_mean']} | "
              f"{group['cached_input_tokens_mean']} | {group['uncached_input_tokens_mean']} | "
              f"{group['output_tokens_mean']} | {group['total_json_bytes_mean']} | "
              f"{group['tool_calls_mean']} | {group['agent_elapsed_ms_mean']/1000:.2f}")


if __name__ == "__main__":
    main()
