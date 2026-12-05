"""Small real-agent grep comparison: three fresh threads, two requests each.

Reuses the audited native app-server/token measurement from run_longitudinal.
Only synthetic loopback MCP data and usage counters are retained. No credentials
are read or copied; config/read is private and used only to disable other MCPs.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import copy
import json
import os
from pathlib import Path
import subprocess
import time

from run_longitudinal import (
    AppServer, DEFAULT_CODEX, DEFAULT_CONFIG, McpClient, STARTUP_PROMPT, STARTUP_SCHEMA,
    classify_first_input, compact, json_bytes, read_json, stop_owned, sum_usage,
    trace_catalogue_audit, utc_now, write_json,
)

INSTRUCTIONS = (
    "Evaluate an unfamiliar synthetic application using only the supplied application tools. "
    "Discover operations from their descriptions. Do not use shell, files, web, other servers "
    "or other agents. Fetch fresh data for each request. Respect its retrieval mode. "
    "Never invent missing fields: use resource reads or more targeted searches if required. "
    "Work accurately and avoid unnecessary data transfer. Return only the requested JSON. "
    "The startup readiness request requires no application calls."
)
MODES = {
    "full": "Retrieval mode full: invoke without grep and obtain the complete result before answering.",
    "grep0": "Retrieval mode grep0: use native grep on command results with context_lines=0. "
             "If this omits required information, retrieve it through resource reads. "
             "All grep calls must retain context_lines=0.",
    "grep2": "Retrieval mode grep2: use native grep on command results with context_lines=2. "
             "If this omits required information, retrieve it through resource reads. "
             "All grep calls must retain context_lines=2.",
}


def start_fixture(args, folder):
    folder.mkdir(parents=True, exist_ok=False)
    process = subprocess.Popen([str(args.fixture), "--output", str(folder)], stdin=subprocess.PIPE,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    deadline = time.monotonic() + 20
    while not (folder / "ready.json").exists():
        if process.poll() is not None:
            raise RuntimeError(f"Synthetic fixture failed: {process.stderr.read().decode(errors='replace')}")
        if time.monotonic() > deadline:
            stop_owned(process)
            raise TimeoutError("Fixture startup timed out")
        time.sleep(0.05)
    return process, read_json(folder / "ready.json")


def payload(reply):
    if "structuredContent" in reply:
        return reply["structuredContent"]
    text = "\n".join(item.get("text", "") for item in reply.get("content", []) if item.get("type") == "text")
    try:
        return json.loads(text)
    except ValueError:
        return text


def probes(args):
    folder = args.output / "probes"
    server, ready = start_fixture(args, folder)
    result = {"dataset": ready, "conditions": {}}
    try:
        mcp = McpClient(ready["endpoint"], 30)
        mcp.catalogue()
        for mode, context in (("full", None), ("grep0", 0), ("grep2", 2)):
            values = {}
            for kind, tool, needle in (("logs", "diagnostics.get_logs", "level=ERROR"),
                                        ("services", "diagnostics.get_services", "degraded")):
                arguments = {"name": tool, "arguments": {}}
                if context is not None:
                    arguments["grep"] = {"text": needle, "context_lines": context}
                value = payload(mcp.request("tools/call", {"name": "cy_tools_call", "arguments": arguments}))
                serialized = compact(value)
                expected = read_json(folder / "oracle.json")["tasks"][0 if kind == "logs" else 1]["expected"]
                required = ([item[field] for item in expected["errors"] for field in ("request", "code", "cause")]
                            if kind == "logs" else [item[field] for item in expected["services"] for field in ("id", "node")])
                values[kind] = {"output_utf8_bytes": len(serialized.encode()),
                                "all_answer_values_present": all(value in serialized for value in required),
                                "matches": len(value["matches"]) if context is not None else None}
                write_json(folder / f"{mode}-{kind}.json", value)
            result["conditions"][mode] = values
        broad = payload(mcp.request("tools/call", {"name": "cy_tools_call", "arguments": {
            "name": "diagnostics.get_logs", "grep": {"text": "ERROR"}}}))
        result["broad_ERROR_query"] = {"matches": len(broad["matches"]), "actual_error_events": 2,
                                      "false_positive_INFO_notes": sum("level=INFO" in hit["text"] for hit in broad["matches"])}
    finally:
        stop_owned(server, b"stop\n")
    write_json(folder / "result.json", result)
    return result


def run_condition(args, mode):
    folder = args.output / mode
    server, ready = start_fixture(args, folder)
    workspace = folder / "workspace"
    workspace.mkdir()
    record = {"mode": mode, "started_utc": utc_now(), "turns": [], "success": False}
    app = None
    try:
        mcp = McpClient(ready["endpoint"], 30)
        tools, _, _ = mcp.catalogue()
        dynamic = [{"type": "function", "name": tool["name"], "deferLoading": False,
                    "description": f'[{tool["name"]}] {tool["description"]}',
                    "inputSchema": tool["inputSchema"]} for tool in tools]
        write_json(folder / "dynamic-tools.json", dynamic)
        app = AppServer(args.codex, workspace, folder)
        app.mcp, app.aliases = mcp, {tool["name"]: tool["name"] for tool in tools}
        app.rpc("initialize", {"clientInfo": {"name": "cymcp_small_grep", "version": "1"},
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
            print(compact({"mode": mode, "turn": index, "correct": turn["answer_correct"],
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
    stats = record.get("fixture_stats", {})
    calls = [event for event in stats.get("audit", []) if event.get("tool") == "cy_tools_call"]
    grep_calls = [event for event in stats.get("audit", []) if event.get("tool") == "cy_resources_grep"]
    context = 0 if mode == "grep0" else 2
    record["condition_respected"] = bool(len(calls) == 2 and (
        all("grep" not in call["arguments"] for call in calls) and not grep_calls if mode == "full"
        else all(call["arguments"].get("grep", {}).get("context_lines", 0) == context and
                 "text" in call["arguments"].get("grep", {}) for call in calls) and
             all(call["arguments"].get("context_lines", 0) == context for call in grep_calls)))
    record["success"] = (len(record["turns"]) == 3 and all(turn.get("answer_correct") and
                         turn.get("status") == "completed" and not turn["unexpected_requests"] and
                         turn["usage_status"] == "complete" for turn in record["turns"]) and
                         record["condition_respected"] and stats.get("log_calls") == 1 and
                         stats.get("service_calls") == 1 and record["fixture_exit_code"] == 0)
    write_json(folder / "result.json", record)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--codex", default=DEFAULT_CODEX, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()
    args.fixture, args.codex, args.output = args.fixture.resolve(), args.codex.resolve(), args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    report = {"started_utc": utc_now(), "protocol": "three fresh threads, two requests each; same five tools; no Code Mode",
              "probes": probes(args)}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        report["runs"] = list(pool.map(lambda mode: run_condition(args, mode), MODES))
    report["success"] = all(run["success"] for run in report["runs"])
    report["finished_utc"] = utc_now()
    write_json(args.output / "results.json", report)
    print(compact({"success": report["success"], "output": str(args.output)}), flush=True)
    return 0 if report["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
