"""Small real-agent comparison of global and category-guided tool discovery.

Two fresh conversations per condition by default; each owns its fixture and has
startup plus two user requests in the same native thread. Reuses the audited
MCP proxy, native traces and exact token accounting from run_longitudinal.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import copy
import csv
import hashlib
import json
from pathlib import Path
import time

from run_grep import start_fixture
from run_longitudinal import (
    AppServer, DEFAULT_CODEX, DEFAULT_CONFIG, McpClient, STARTUP_PROMPT, STARTUP_SCHEMA,
    classify_first_input, compact, read_json, stop_owned, sum_usage,
    trace_catalogue_audit, utc_now, write_json,
)

INSTRUCTIONS = (
    "Evaluate an unfamiliar synthetic application using only the supplied application tools. "
    "Discover function names from returned tool-search metadata; do not guess them. "
    "Load each selected function's full schema before invoking it. Respect the user's discovery mode. "
    "Never use shell, files, web, other servers, other agents, grep or Code Mode. "
    "Fetch current data for each request; discovery metadata may be reused across requests. "
    "Do not repeat a successful business call. Work accurately and avoid unnecessary data transfer. "
    "Return only the requested JSON. The startup readiness request requires no application calls."
)
MODES = {
    "plain": "Discovery mode for this conversation: use global cy_tools_search queries. "
             "Do not use view=categories or the category filter.",
    "group": "Discovery mode for this conversation: first inspect view=categories once, then "
             "find function names through category-filtered cy_tools_search queries. You may "
             "combine category and query, and reuse the category list for later requests.",
}


def selection_metrics(record, stats):
    audit = [event for event in stats.get("audit", []) if event.get("tool")]
    searches = [event for event in audit if event["tool"] == "cy_tools_search"]
    groups = [event for event in searches if event["arguments"].get("view", "tools") == "categories"]
    functions = [event for event in searches if event not in groups]
    filtered = [event for event in functions if event["arguments"].get("category")]
    record["condition_respected"] = bool(searches and (
        not groups and not filtered if record["mode"] == "plain" else
        groups and searches[0] in groups and len(filtered) == len(functions)))
    required = [call for turn in record["turns"] for call in turn.get("required_calls", [])]
    calls = [{"name": event["arguments"].get("name"),
              "arguments": event["arguments"].get("arguments", {})} for event in audit
             if event["tool"] == "cy_tools_call"]
    record["native_selection_exact"] = calls == required and stats.get("native_calls") == required
    record["native_calls"] = calls
    record["extra_or_wrong_calls"] = [call for call in calls if call not in required]
    seen, described, grounded = set(), set(), True
    for event in audit:
        if event["tool"] == "cy_tools_search":
            seen.update(event.get("returned_tools", []))
        elif event["tool"] == "cy_tools_describe":
            name = event["arguments"].get("name")
            grounded &= name in seen
            described.add(name)
        elif event["tool"] == "cy_tools_call":
            grounded &= event["arguments"].get("name") in described
    record["selection_grounded_in_search_and_schema"] = grounded
    record["discovery"] = {
        "search_calls": len(searches), "category_list_calls": len(groups),
        "category_filtered_searches": len(filtered), "global_searches": len(functions) - len(filtered),
        "schema_calls": sum(event["tool"] == "cy_tools_describe" for event in audit),
        "empty_function_searches": sum(not event.get("returned_tools") for event in functions),
        "unrelated_schema_calls": sum(event["tool"] == "cy_tools_describe" and
            event["arguments"].get("name") not in {call["name"] for call in required} for event in audit),
        "returned_function_summaries": sum(len(event.get("returned_tools", [])) for event in searches),
        "search_queries": [event["arguments"] for event in searches],
        "tool_errors": sum(event.get("success") is False for event in audit),
    }


def run_one(args, condition):
    mode, repeat = condition
    folder = args.output / f"{mode}{repeat}"
    server, ready = start_fixture(args, folder)
    workspace = folder / "workspace"
    workspace.mkdir()
    record = {"mode": mode, "repeat": repeat, "started_utc": utc_now(),
              "turns": [], "success": False, "usage": None}
    app = None
    try:
        if ready["native_tools"] != 240 or ready["categories"] != 12:
            raise RuntimeError("Unexpected benchmark catalogue")
        mcp = McpClient(ready["endpoint"], 30)
        tools, _, _ = mcp.catalogue()
        dynamic = [{"type": "function", "name": tool["name"], "deferLoading": False,
                    "description": f'[{tool["name"]}] {tool["description"]}',
                    "inputSchema": tool["inputSchema"]} for tool in tools]
        write_json(folder / "dynamic-tools.json", dynamic)
        record["dynamic_tools_sha256"] = hashlib.sha256(compact(dynamic).encode()).hexdigest()
        record["native_catalogue_sha256"] = hashlib.sha256((folder / "catalogue.json").read_bytes()).hexdigest()
        app = AppServer(args.codex, workspace, folder)
        app.mcp, app.aliases = mcp, {tool["name"]: tool["name"] for tool in tools}
        app.rpc("initialize", {"clientInfo": {"name": "cymcp_categories", "version": "1"},
                               "capabilities": {"experimentalApi": True}}, time.monotonic() + 30)
        app.send({"method": "initialized", "params": {}})
        private_config = app.rpc("config/read", {"cwd": str(workspace), "includeLayers": False},
                                 time.monotonic() + 30, private=True)
        names = list((private_config.get("config", {}).get("mcp_servers") or {}).keys())
        del private_config
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["mcp_servers"] = {name: {"enabled": False} for name in names}
        started = app.rpc("thread/start", {"cwd": str(workspace), "approvalPolicy": "never",
                          "sandbox": "read-only", "ephemeral": True, "experimentalRawEvents": True,
                          "config": config, "developerInstructions": INSTRUCTIONS,
                          "dynamicTools": dynamic}, time.monotonic() + 60)
        if started.get("instructionSources"):
            raise RuntimeError("Unexpected filesystem instructions loaded")
        app.thread_id = started["thread"]["id"]
        record.update({"thread_id": app.thread_id, "model": started.get("model"),
                       "model_provider": started.get("modelProvider")})
        tasks = [{"kind": "startup", "prompt": STARTUP_PROMPT, "schema": STARTUP_SCHEMA,
                  "expected": {"ready": True}}] + read_json(folder / "oracle.json")["tasks"]
        for index, task in enumerate(tasks):
            turn = {"turn": index, "kind": task["kind"], "expected": task["expected"],
                    "required_calls": task.get("required_calls", [])}
            prompt = task["prompt"] if index == 0 else MODES[mode] + "\n\n" + task["prompt"]
            write_json(folder / f"turn-{index}-input.json", {"prompt": prompt, "schema": task["schema"]})
            app.turn(app.thread_id, prompt, task["schema"], turn, args.timeout)
            classify_first_input(folder, turn)
            turn["answer_correct"] = turn.get("answer") == task["expected"]
            record["turns"].append(turn)
            record["usage"] = sum_usage(app.usage_records)
            if index == 0:
                record["catalogue_audit"] = trace_catalogue_audit(folder, dynamic)
            write_json(folder / "result.json", record)
            print(compact({"mode": mode, "repeat": repeat, "turn": index,
                           "correct": turn["answer_correct"], "status": turn["status"],
                           "usage": turn["measured_usage"]}), flush=True)
            if turn["status"] != "completed" or record["catalogue_audit"]["status"] != "verified":
                break
    except Exception as error:
        record["error"] = str(error)
    finally:
        if app:
            app.close()
        stop_owned(server, b"stop\n")
        record["fixture_exit_code"] = server.returncode
        if (folder / "stats.json").exists():
            record["fixture_stats"] = read_json(folder / "stats.json")
    selection_metrics(record, record.get("fixture_stats", {}))
    record["success"] = (len(record["turns"]) == 3 and all(turn.get("answer_correct") and
        turn.get("status") == "completed" and not turn["unexpected_requests"] and
        turn["usage_status"] == "complete" for turn in record["turns"]) and
        record["condition_respected"] and record["selection_grounded_in_search_and_schema"] and
        record["fixture_exit_code"] == 0)
    write_json(folder / "result.json", record)
    return record


def export(args, raw):
    runs, rows = [], []
    for record in raw["runs"]:
        run = {key: record.get(key) for key in (
            "mode", "repeat", "model", "success", "usage", "condition_respected", "native_selection_exact",
            "selection_grounded_in_search_and_schema", "native_calls", "extra_or_wrong_calls", "discovery",
            "dynamic_tools_sha256", "native_catalogue_sha256")}
        run["catalogue_verified"] = record.get("catalogue_audit", {}).get("status") == "verified"
        run["source_sha256"] = hashlib.sha256((args.output / f'{record["mode"]}{record["repeat"]}' / "result.json").read_bytes()).hexdigest()
        run["turns"] = []
        for turn in record["turns"]:
            item = {key: turn[key] for key in ("turn", "kind", "expected", "answer", "answer_correct",
                "first_input_tokens", "measured_usage", "measured_cumulative_usage", "tool_statistics")}
            item["model_responses"] = sum(not entry["duplicate"] for entry in turn["completions"])
            item["compactions"] = len(turn["compactions"])
            run["turns"].append(item)
            rows.append({"mode": record["mode"], "repeat": record["repeat"], "turn": turn["turn"],
                "kind": turn["kind"], "correct": turn["answer_correct"],
                "first_input_tokens": turn["first_input_tokens"], **turn["measured_usage"],
                "cumulative_total_tokens": turn["measured_cumulative_usage"]["totalTokens"],
                "tool_calls": turn["tool_statistics"]["calls"],
                "output_bytes": turn["tool_statistics"]["output_utf8_bytes"]})
        run["all_tool_output_bytes"] = sum(t["tool_statistics"]["output_utf8_bytes"] for t in record["turns"])
        run["all_tool_calls"] = sum(t["tool_statistics"]["calls"] for t in record["turns"])
        runs.append(run)
    summary = {"schema_version": 1, "started_utc": raw["started_utc"], "finished_utc": raw["finished_utc"],
               "success": raw["success"], "protocol": raw["protocol"], "runs": runs,
               "identical_sdk_tool_definitions": len({run["dynamic_tools_sha256"] for run in runs}) == 1,
               "identical_business_catalogues": len({run["native_catalogue_sha256"] for run in runs}) == 1,
               "usage_source": "rawResponse/completed.usage; unique (threadId,responseId); input+output, cached input included",
               "limitations": ["Two fresh conversations per condition by default; indicative, no statistical or monetary claim.",
                               "Discovery strategy is prescribed, not autonomously selected.",
                               "Identical SDK schemas expose categories even in control; compares navigation strategy, not removing category schema bytes.",
                               "Initial tokens include common native instructions/tools. Cache hits and strategy prompts differ."]}
    if args.export:
        args.export.parent.mkdir(parents=True, exist_ok=True)
        write_json(args.export.with_suffix(".json"), summary)
        with args.export.with_suffix(".csv").open("w", encoding="utf-8", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--codex", default=DEFAULT_CODEX, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--export", type=Path)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--parallel", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()
    if not 1 <= args.repeats <= 3 or not 1 <= args.parallel <= 3 or not 1 <= args.timeout <= 300:
        parser.error("Require 1..3 repeats, 1..3 concurrent agents and 1..300 seconds per turn")
    args.fixture, args.codex, args.output = args.fixture.resolve(), args.codex.resolve(), args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    report = {"started_utc": utc_now(), "protocol": "240 functions, 12 categories; fresh threads, startup + two requests each; same five SDK tools, no Code Mode"}
    conditions = [(mode, repeat) for repeat in range(1, args.repeats + 1)
                  for mode in (("plain", "group") if repeat % 2 else ("group", "plain"))]
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.parallel) as pool:
        report["runs"] = list(pool.map(lambda condition: run_one(args, condition), conditions))
    report["success"] = all(run["success"] for run in report["runs"])
    report["finished_utc"] = utc_now()
    write_json(args.output / "results.json", report)
    summary = export(args, report)
    print(compact({"success": report["success"], "runs": [{key: run[key] for key in (
        "mode", "repeat", "success", "usage", "discovery", "native_selection_exact")} for run in summary["runs"]]}), flush=True)
    return 0 if report["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
