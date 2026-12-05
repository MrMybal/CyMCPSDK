"""Fresh agents with/without the optional documentation index; real CyDoc assets.

Both conditions retain the same documents and an ordinary help-link operation.
Only ToolGatewayOptions.documentation is toggled. No document text, address or
answer value is supplied in the initial model context. Tokens are native usage.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import copy
import csv
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

from run_longitudinal import (
    AppServer, DEFAULT_CODEX, DEFAULT_CONFIG, McpClient, STARTUP_PROMPT, STARTUP_SCHEMA,
    classify_first_input, compact, read_json, stop_owned, sum_usage,
    trace_catalogue_audit, utc_now, write_json,
)

INSTRUCTIONS = (
    "Evaluate an unfamiliar synthetic application using only the supplied application tools. "
    "Discover documentation and function names from the exposed metadata; do not guess resource URIs. "
    "Read and use the application's AI guide and manual when the request requires them. "
    "For a CyDoc manual, use its supplied machine-readable resource to read actual pages; "
    "its HTML entry is a human reader shell. Load native function schemas before invoking them. "
    "Do not use shell, host files, web, other servers, other agents or Code Mode. "
    "Documentation read earlier in this conversation may be reused. Do not repeat a successful "
    "business call. Work accurately and avoid unnecessary data transfer. Return only the requested JSON. "
    "The startup readiness request requires no application calls."
)


def start_fixture(args, folder, mode):
    folder.mkdir(parents=True, exist_ok=False)
    process = subprocess.Popen([str(args.fixture), "--mode", mode, "--documents", str(args.documents),
                                "--output", str(folder)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE,
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    deadline = time.monotonic() + 20
    while not (folder / "ready.json").exists():
        if process.poll() is not None:
            raise RuntimeError(f"Fixture failed: {process.stderr.read().decode(errors='replace')}")
        if time.monotonic() > deadline:
            stop_owned(process)
            raise TimeoutError("Documentation fixture startup timed out")
        time.sleep(0.05)
    return process, read_json(folder / "ready.json")


def audit_documentation(record, stats):
    audit = stats.get("audit", [])
    calls = [event for event in audit if event.get("tool")]
    indexes = [event for event in calls if event["tool"] == "cy_tools_search" and
               event["arguments"].get("view") == "documentation"]
    natives = [event["data"] for call in audit for event in call.get("events", [])
               if event["type"] == "benchmark.native_call"]
    plans = [call for call in calls if call["tool"] == "cy_tools_call" and
             call["arguments"].get("name") == "exports.prepare_plan"]
    before_first_plan = []
    for event in calls:
        if event in plans:
            break
        before_first_plan.append(event)
    def delivered(document_id, fact):
        return any(event.get("success") and event.get(fact) and
                   any(e["type"] == "benchmark.document_read" and e["data"]["id"] == document_id
                       for e in event.get("events", [])) for event in before_first_plan)
    reads = [event["data"] for call in audit for event in call.get("events", [])
             if event["type"] == "benchmark.document_read"]
    record["documentation_audit"] = {
        "used_index": bool(indexes), "index_calls": len(indexes),
        "help_link_calls": sum(call["name"] == "help.documentation" for call in natives),
        "ai_fact_read_before_plan": delivered("ai", "ai_fact_delivered"),
        "cydoc_policy_read_before_plan": delivered("cydoc-manifest", "manual_policy_delivered"),
        "cydoc_preset_read_before_plan": delivered("cydoc-manifest", "manual_preset_delivered"),
        "document_reads": {name: sum(read["id"] == name for read in reads)
                           for name in ("ai", "cydoc-manifest", "cydoc-reader")},
        "document_bytes_read": sum(read["bytes"] for read in reads),
        "document_reads_during_startup": sum(e["type"] == "benchmark.document_read"
            for call in audit if call.get("turn", 0) == 0 for e in call.get("events", [])),
        "plan_attempts": len(plans), "successful_plans": sum(call.get("success") is True for call in plans),
        "tool_errors": sum(call.get("success") is False for call in calls),
        "native_calls": natives,
    }
    record["index_usage_matches_condition"] = not indexes if record["mode"] == "plain" else True
    # Index use is observed, not forced. An enabled agent may choose ordinary help instead.
    evidence = record["documentation_audit"]
    record["documentation_used"] = all(evidence[key] for key in (
        "ai_fact_read_before_plan", "cydoc_policy_read_before_plan", "cydoc_preset_read_before_plan"))


def run_one(args, condition):
    mode, repeat = condition
    folder = args.output / f"{mode}{repeat}"
    server, ready = start_fixture(args, folder, mode)
    workspace = folder / "workspace"
    workspace.mkdir()
    record = {"mode": mode, "repeat": repeat, "started_utc": utc_now(),
              "turns": [], "success": False, "usage": None}
    app = None
    try:
        if ready["mode"] != mode or ready["bootstrap_links_or_facts"]:
            raise RuntimeError("Unexpected fixture mode or startup document leak")
        mcp = McpClient(ready["endpoint"], 30)
        tools, _, _ = mcp.catalogue()
        if len(tools) != 5:
            raise RuntimeError("Expected the five real gateway tools")
        dynamic = [{"type": "function", "name": tool["name"], "deferLoading": False,
                    "description": f'[{tool["name"]}] {tool["description"]}',
                    "inputSchema": tool["inputSchema"]} for tool in tools]
        write_json(folder / "dynamic-tools.json", dynamic)
        record["dynamic_tools_sha256"] = hashlib.sha256(compact(dynamic).encode()).hexdigest()
        record["native_catalogue_sha256"] = hashlib.sha256((folder / "catalogue.json").read_bytes()).hexdigest()
        app = AppServer(args.codex, workspace, folder)
        app.mcp, app.aliases = mcp, {tool["name"]: tool["name"] for tool in tools}
        app.rpc("initialize", {"clientInfo": {"name": "cymcp_documentation", "version": "1"},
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
            turn = {"turn": index, "kind": task["kind"], "expected": task["expected"]}
            write_json(folder / f"turn-{index}-input.json", {"prompt": task["prompt"], "schema": task["schema"]})
            app.turn(app.thread_id, task["prompt"], task["schema"], turn, args.timeout)
            classify_first_input(folder, turn)
            turn["answer_correct"] = turn.get("answer") == task["expected"]
            record["turns"].append(turn)
            record["usage"] = sum_usage(app.usage_records)
            if index == 0:
                record["catalogue_audit"] = trace_catalogue_audit(folder, dynamic)
            write_json(folder / "result.json", record)
            print(compact({"mode": mode, "repeat": repeat, "turn": index, "correct": turn["answer_correct"],
                           "status": turn["status"], "usage": turn["measured_usage"]}), flush=True)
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
    audit_documentation(record, record.get("fixture_stats", {}))
    evidence = record["documentation_audit"]
    record["success"] = (len(record["turns"]) == 3 and all(turn.get("answer_correct") and
        turn.get("status") == "completed" and not turn["unexpected_requests"] and
        turn["usage_status"] == "complete" for turn in record["turns"]) and record["documentation_used"] and
        record["index_usage_matches_condition"] and evidence["document_reads_during_startup"] == 0 and
        evidence["plan_attempts"] == 1 and evidence["successful_plans"] == 1 and record["fixture_exit_code"] == 0)
    write_json(folder / "result.json", record)
    return record


def export(args, raw):
    runs, rows = [], []
    for record in raw["runs"]:
        run = {key: record.get(key) for key in ("mode", "repeat", "model", "success", "usage",
            "documentation_audit", "documentation_used", "dynamic_tools_sha256", "native_catalogue_sha256")}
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
    result = {"schema_version": 1, "started_utc": raw["started_utc"], "finished_utc": raw["finished_utc"],
              "protocol": raw["protocol"], "success": raw["success"], "runs": runs,
              "cyDoc_provenance": read_json(args.documents.parent / "provenance.json"),
              "identical_business_catalogues": len({run["native_catalogue_sha256"] for run in runs}) == 1,
              "usage_source": "rawResponse/completed.usage; unique (threadId,responseId); input+output, cached input included",
              "limitations": ["Two fresh agents per condition; indicative, no statistical or monetary claim.",
                  "Both modes have the same docs and ordinary help-link function; only the real index option is toggled.",
                  "Common prompts do not force index use; actual retrieval choices are audited.",
                  "CyDoc is read through its real generated manifest via an explicit host resource; HTML rendering is not tested.",
                  "Initial tokens include common native instructions/tools. Cache hits may vary."]}
    if args.export:
        args.export.parent.mkdir(parents=True, exist_ok=True)
        write_json(args.export.with_suffix(".json"), result)
        with args.export.with_suffix(".csv").open("w", encoding="utf-8", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--documents", required=True, type=Path)
    parser.add_argument("--codex", default=DEFAULT_CODEX, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--export", type=Path)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--parallel", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()
    if not 1 <= args.repeats <= 3 or not 1 <= args.parallel <= 3 or not 1 <= args.timeout <= 300:
        parser.error("Require 1..3 repeats, 1..3 concurrent agents and 1..300 seconds per turn")
    args.fixture, args.codex = args.fixture.resolve(), args.codex.resolve()
    args.output, args.documents = args.output.resolve(), args.documents.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    report = {"started_utc": utc_now(), "protocol": "real CyDoc 0.2.0 + AI sidecar; four fresh agents, startup + two requests each; only index availability differs"}
    conditions = [(mode, repeat) for repeat in range(1, args.repeats + 1)
                  for mode in (("plain", "index") if repeat % 2 else ("index", "plain"))]
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.parallel) as pool:
        report["runs"] = list(pool.map(lambda condition: run_one(args, condition), conditions))
    report["success"] = all(run["success"] for run in report["runs"])
    report["finished_utc"] = utc_now()
    write_json(args.output / "results.json", report)
    summary = export(args, report)
    print(compact({"success": report["success"], "runs": [{key: run[key] for key in (
        "mode", "repeat", "success", "usage", "documentation_audit")} for run in summary["runs"]]}), flush=True)
    return 0 if report["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
