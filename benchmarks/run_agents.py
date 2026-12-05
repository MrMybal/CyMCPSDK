"""Run real, fresh Codex agents against the local SDK MCP benchmark fixture.

No credentials are read or copied. Codex uses its existing authentication. Results
contain synthetic tool data and native usage counters. No SDK runtime needs Python.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import os
from pathlib import Path
import random
import subprocess
import time


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def execute_one(fixture, codex, root, mode, task, repeat, timeout):
    name = f"{task}-{mode}-{repeat}"
    folder = root / name
    workspace = folder / "workspace"
    workspace.mkdir(parents=True, exist_ok=False)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    record = {"run": name, "mode": mode, "task": task, "repeat": repeat,
              "fresh_context": True, "usage": None, "success": False}
    with (folder / "server.stdout.txt").open("wb") as server_out, (folder / "server.stderr.txt").open("wb") as server_err:
        fixture_mode = "code" if mode == "code_required" else mode
        server = subprocess.Popen([str(fixture), "--mode", fixture_mode, "--output", str(folder)],
                                  stdin=subprocess.PIPE, stdout=server_out, stderr=server_err,
                                  creationflags=flags)
        try:
            for _ in range(300):
                if (folder / "ready.json").exists():
                    break
                if server.poll() is not None:
                    raise RuntimeError(f"Fixture exited {server.returncode}")
                time.sleep(0.05)
            else:
                raise TimeoutError("Fixture did not become ready")
            ready = read_json(folder / "ready.json")
            oracle = read_json(folder / "oracle.json")["tasks"][task]
            expected = oracle["expected"]
            record["expected"] = expected
            schema = {"type": "object", "properties": {}, "required": list(expected),
                      "additionalProperties": False}
            for key, value in expected.items():
                schema["properties"][key] = ({"type": "array", "items": {"type": "string"}}
                                              if isinstance(value, list) else {"type": "integer"})
            write_json(folder / "schema.json", schema)
            prompt = ("You are a fresh agent evaluating an unfamiliar application API. "
                      "Complete the task using only the MCP server named cybench. "
                      "Discover its capabilities from the exposed tool descriptions. "
                      "Do not use shell, filesystem, web, other servers, or other agents. "
                      "Do not read local files or infer the answer without retrieving the data. "
                      "Work accurately and avoid unnecessary data transfer. "
                      "Use only the synthetic application state; the task authorizes its requested mutation. "
                      "Return only the requested JSON object, without commentary.\n\n" + oracle["prompt"])
            if mode == "code_required":
                prompt += ("\n\nExecution constraint for this condition: use cy_tools_execute for local "
                           "filtering and aggregation. Keep the full inventory inside its JavaScript VM "
                           "and return only the final requested answer. Read its tool description for the API.")
            (folder / "prompt.txt").write_text(prompt, encoding="utf-8")
            command = [str(codex), "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
                       "--sandbox", "read-only", "--json", "--color", "never", "--cd", str(workspace),
                       "--disable", "shell_tool", "--disable", "multi_agent", "--disable", "plugins",
                       "--disable", "skill_search", "--enable", "skip_host_skill_discovery",
                       "-c", "suppress_unstable_features_warning=true",
                       "-c", 'web_search="disabled"', "-c", "tool_output_token_limit=100000",
                       "-c", f'mcp_servers.cybench.url="{ready["endpoint"]}"',
                       "-c", 'mcp_servers.cybench.default_tools_approval_mode="approve"',
                       "--output-schema", str(folder / "schema.json"),
                       "--output-last-message", str(folder / "answer.json"), "-"]
            record["command"] = command
            started = time.monotonic()
            with (folder / "events.jsonl").open("wb") as output, (folder / "agent.stderr.txt").open("wb") as errors:
                agent = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=errors,
                                         cwd=workspace, creationflags=flags)
                try:
                    agent.communicate(prompt.encode("utf-8"), timeout=timeout)
                except subprocess.TimeoutExpired:
                    agent.terminate()
                    try:
                        agent.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        agent.kill()
                        agent.wait()
                    record["timeout"] = True
                record["exit_code"] = agent.returncode
            record["agent_elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
            events = []
            for line in (folder / "events.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
            record["thread_ids"] = [e["thread_id"] for e in events if e.get("type") == "thread.started"]
            usages = [e["usage"] for e in events if e.get("type") == "turn.completed"]
            if usages:
                record["usage"] = {key: sum(u.get(key, 0) for u in usages) for key in set().union(*(u.keys() for u in usages))}
            items = [e["item"] for e in events if e.get("type") == "item.completed"]
            record["agent_errors"] = [item for item in items if item.get("type") == "error"]
            record["agent_tools"] = [{k: item[k] for k in ("type", "server", "tool", "status") if k in item}
                                     for item in items if item.get("type") not in ("agent_message", "reasoning", "todo_list", "plan", "error")]
            record["unexpected_tools"] = [item for item in record["agent_tools"]
                                           if item["type"] != "mcp_tool_call" or item.get("server") != "cybench"]
            try:
                record["answer"] = read_json(folder / "answer.json")
            except (OSError, ValueError):
                record["answer"] = None
            record["answer_correct"] = record["answer"] == expected
        except Exception as error:
            record["error"] = str(error)
        finally:
            try:
                server.communicate(b"stop\n", timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                server.terminate()
                server.wait(timeout=10)
            record["server_exit_code"] = server.returncode
    if (folder / "stats.json").exists():
        record["mcp"] = read_json(folder / "stats.json")
        selection = record["mcp"].get("selection", {})
        record["mutation_correct"] = (selection.get("matches_oracle", False)
                                      and selection.get("mutation_attempts") == 1
                                      if task == "complex" else selection.get("mutation_attempts") == 0)
        record["used_code_mode"] = "cy_tools_execute" in record["mcp"].get("mcp", {}).get("by_tool", {})
    record["success"] = (record.get("answer_correct", False) and record.get("exit_code") == 0
                         and record["server_exit_code"] == 0 and not record.get("unexpected_tools", [])
                         and record.get("mutation_correct", False) and not record.get("timeout", False)
                         and (mode != "code_required" or record.get("used_code_mode", False)))
    write_json(folder / "result.json", record)
    print(json.dumps({key: record.get(key) for key in ("run", "success", "error", "agent_elapsed_ms", "usage")}), flush=True)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--codex", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--parallel", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--modes", nargs="+", default=["direct", "gateway", "code", "code_required"],
                        choices=["direct", "gateway", "code", "code_required"])
    parser.add_argument("--tasks", nargs="+", default=["simple", "complex"], choices=["simple", "complex"])
    args = parser.parse_args()
    if not 1 <= args.parallel <= 3 or not 1 <= args.repeats <= 10 or not 1 <= args.timeout <= 900:
        parser.error("Require 1..3 concurrent agents, 1..10 repetitions, timeout 1..900 seconds")
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    version = subprocess.run([str(args.codex.resolve()), "--version"], capture_output=True, text=True, check=True).stdout.strip()
    jobs = [(mode, task, repeat) for repeat in range(1, args.repeats+1) for task in args.tasks for mode in args.modes]
    random.Random(20261205).shuffle(jobs)
    manifest = {"schema_version": 1, "started_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "codex_version": version, "model_selection": "CLI built-in default; no model override",
                "history": "new ephemeral session for every run, no resume and no inherited conversation",
                "isolation": "ignore user config; shell, web, plugins, skills discovery and subagents disabled",
                "mcp_approval": "approve only the reviewed synthetic cybench server for this invocation; no persistent config change",
                "guidance": "direct/gateway/code use identical prompts; code_required adds an explicit cy_tools_execute constraint",
                "tool_output_token_limit": 100000, "seed": 20261205, "repeats": args.repeats,
                "parallel": args.parallel, "order": jobs,
                "byte_scope": "exact UTF-8 bytes of compact reserialized MCP JSON; excludes HTTP/TCP framing and provider traffic",
                "token_scope": "native turn.completed counters including shared Codex context, not a byte-to-token estimate"}
    write_json(args.output / "manifest.json", manifest)
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.parallel) as pool:
        futures = [pool.submit(execute_one, args.fixture.resolve(), args.codex.resolve(), args.output, *job, args.timeout)
                   for job in jobs]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())
            write_json(args.output / "results.json", results)
    ids = [thread for run in results for thread in run.get("thread_ids", [])]
    manifest["finished_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    manifest["unique_thread_count"] = len(set(ids))
    manifest["run_count"] = len(results)
    manifest["all_threads_unique"] = len(ids) == len(set(ids)) == len(results)
    manifest["success_count"] = sum(run["success"] for run in results)
    write_json(args.output / "manifest.json", manifest)
    print(json.dumps({"finished": len(results), "passed": manifest["success_count"], "unique_threads": len(set(ids))}), flush=True)


if __name__ == "__main__":
    main()
