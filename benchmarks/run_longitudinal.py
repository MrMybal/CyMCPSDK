"""Measure one native Codex conversation through startup and 40 changing requests.

Each condition owns one fixture, one app-server and one ephemeral thread.  The
controlled MCP client paginates the entire catalogue before exposing dynamic
tools.  Only the new user message is sent at each turn; Codex owns the history.
Authentication stays in Codex's native login store.  config/read responses and
app-server stderr are deliberately never written to benchmark artifacts.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_CODEX = Path(os.environ.get("APPDATA", "")) / (
    "npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/"
    "vendor/x86_64-pc-windows-msvc/bin/codex.exe")
TOKEN_KEYS = ("inputTokens", "cachedInputTokens", "cacheWriteInputTokens",
              "outputTokens", "reasoningOutputTokens", "totalTokens")
DEFAULT_CONFIG = {
    "features.code_mode": {"enabled": False, "direct_only_tool_namespaces": ["functions"]},
    "features.shell_tool": False,
    "features.unified_exec": False,
    "agents.enabled": False,
    "skills.include_instructions": False,
    "features.skill_search": False,
    "features.skip_host_skill_discovery": True,
    "features.apps": False,
    "features.plugins": False,
    "features.memories": False,
    "features.async_compaction": False,
    "features.incremental_tools": False,
    "features.incremental_tools_legacy": False,
    "project_doc_max_bytes": 0,
    "web_search": "disabled",
    "tool_output_token_limit": 100000,
    "suppress_unstable_features_warning": True,
}
DEVELOPER_INSTRUCTIONS = (
    "You are evaluating an unfamiliar synthetic application API. Complete each request "
    "using only the supplied application tools. Discover capabilities from their descriptions. "
    "Do not use shell, filesystem, web, other servers, other agents, or external knowledge. "
    "Do not read local files or infer an answer without retrieving the current request's data. "
    "This conversation contains independent requests: snapshots and pricing rules change with "
    "request_id. Fetch a fresh snapshot for each request and pass its request_id to every "
    "business operation. Earlier answers are not a source of current business data. "
    "The current request authorizes its requested mutation. Work accurately and avoid "
    "unnecessary data transfer. If cy_tools_execute is available, perform local filtering, "
    "aggregation, sorting and arithmetic there, keep full datasets in its JavaScript VM, "
    "and return only the final requested answer. Otherwise use the available application "
    "operations normally. Return only the requested JSON object, without commentary. "
    "The startup readiness request requires no application calls."
)
STARTUP_PROMPT = 'Reply only with {"ready":true}. Do not call any tools.'
STARTUP_SCHEMA = {"type": "object", "properties": {"ready": {"type": "boolean", "const": True}},
                  "required": ["ready"], "additionalProperties": False}


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def json_bytes(value):
    return len(compact(value).encode("utf-8"))


def write_json(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def response_schema(schema):
    # Responses strict JSON schemas reject uniqueItems. The SDK still validates
    # it on cart inputs, and the independent oracle checks the exact final IDs.
    if isinstance(schema, dict):
        return {key: response_schema(value) for key, value in schema.items() if key != "uniqueItems"}
    if isinstance(schema, list):
        return [response_schema(value) for value in schema]
    return schema


def read_jsonl(path):
    if not Path(path).exists():
        return []
    result = []
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            result.append(json.loads(line))
        except ValueError:
            # A live audit may have one not-yet-complete final line.
            continue
    return result


def stop_owned(process, graceful=None):
    if process is None or process.poll() is not None:
        return
    if graceful is not None:
        try:
            process.communicate(graceful, timeout=15)
            return
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


class RpcError(RuntimeError):
    def __init__(self, method, error):
        self.method, self.error = method, error
        super().__init__(f"{method}: {compact(error)}")


class McpClient:
    """An explicitly paginated, legacy-2025 HTTP MCP client, without proxies."""

    def __init__(self, endpoint, timeout):
        parsed = urllib.parse.urlparse(endpoint)
        if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("The fixture endpoint must be loopback HTTP")
        self.endpoint, self.timeout = endpoint, timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.session = None
        self.protocol = "2025-11-25"
        self.counter = 0
        self.lock = threading.Lock()
        self.calls = []

    def request(self, method, params, timeout=None, notification=False):
        with self.lock:
            self.counter += 1
            rpc_id = self.counter
        value = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            value["id"] = rpc_id
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": self.protocol}
        if self.session:
            headers["MCP-Session-Id"] = self.session
        started = time.monotonic()
        entry = {"method": method, "id": value.get("id"), "request_json_bytes": json_bytes(value)}
        try:
            request = urllib.request.Request(self.endpoint, compact(value).encode("utf-8"), headers)
            with self.opener.open(request, timeout=timeout or self.timeout) as response:
                self.session = response.headers.get("MCP-Session-Id", self.session)
                body = response.read(64 * 1024 * 1024 + 1)
                if len(body) > 64 * 1024 * 1024:
                    raise RuntimeError("MCP reply exceeds 64 MiB; refusing silent truncation")
                text = body.decode("utf-8-sig")
                if not text.strip():
                    result = None
                elif response.headers.get("Content-Type", "").startswith("text/event-stream"):
                    messages = [json.loads(line[5:].strip()) for line in text.splitlines()
                                if line.startswith("data:") and line[5:].strip() != "[DONE]"]
                    result = next((message for message in reversed(messages)
                                   if message.get("id") == value.get("id")), None)
                else:
                    result = json.loads(text)
            if not notification:
                if not isinstance(result, dict) or result.get("id") != rpc_id:
                    raise RuntimeError(f"MCP {method} returned no matching JSON-RPC response")
                if "error" in result:
                    raise RpcError(method, result["error"])
            entry["response_json_bytes"] = json_bytes(result) if result is not None else 0
            entry["success"] = not (isinstance(result, dict) and
                                     result.get("result", {}).get("isError", False))
            return result.get("result") if isinstance(result, dict) else None
        except urllib.error.HTTPError as error:
            body = error.read(64 * 1024).decode("utf-8", errors="replace")
            entry["success"] = False
            raise RpcError(method, {"http_status": error.code, "body": body}) from error
        except Exception:
            entry["success"] = False
            raise
        finally:
            entry["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
            with self.lock:
                self.calls.append(entry)

    def catalogue(self):
        initialized = self.request("initialize", {
            "protocolVersion": self.protocol, "capabilities": {},
            "clientInfo": {"name": "cymcp-longitudinal-benchmark", "version": "1"}})
        negotiated = initialized.get("protocolVersion")
        if negotiated != self.protocol:
            raise RuntimeError(f"Expected legacy {self.protocol}, negotiated {negotiated!r}")
        self.request("notifications/initialized", {}, notification=True)
        tools, pages, seen = [], [], set()
        cursor = None
        for _ in range(10001):
            result = self.request("tools/list", {} if cursor is None else {"cursor": cursor})
            page = result.get("tools")
            if not isinstance(page, list):
                raise RuntimeError("tools/list omitted its tools array")
            tools.extend(page)
            pages.append({"count": len(page), "nextCursor": result.get("nextCursor"),
                          "json_bytes": json_bytes(result)})
            cursor = result.get("nextCursor")
            if cursor in (None, ""):
                break
            if cursor in seen:
                raise RuntimeError("Cyclic tools/list pagination")
            seen.add(cursor)
        else:
            raise RuntimeError("tools/list pagination did not end")
        return tools, pages, initialized


class AppServer:
    """Line JSON-RPC with a draining reader and concurrent HTTP tool callbacks."""

    def __init__(self, codex, workspace, folder):
        self.queue = queue.Queue()
        self.pending = []
        self.counter = 0
        self.event_index = 0
        self.stderr_bytes = 0
        self.log = (folder / "events.jsonl").open("w", encoding="utf-8")
        self.current = None
        self.thread_id = None
        self.tool_futures = {}
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self.seen_responses = set()
        self.usage_records = []
        self.latest_usage = None
        environment = os.environ.copy()
        environment["CODEX_ROLLOUT_TRACE_ROOT"] = str(folder / "traces")
        self.process = subprocess.Popen([str(codex), "app-server"], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        cwd=workspace, env=environment,
                                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        self.reader = threading.Thread(target=self._read_stdout, daemon=True)
        self.reader.start()
        self.stderr_reader = threading.Thread(target=self._discard_stderr, daemon=True)
        self.stderr_reader.start()

    def _read_stdout(self):
        try:
            for line in self.process.stdout:
                try:
                    value = json.loads(line)
                except ValueError:
                    self.queue.put(RuntimeError("App-server emitted invalid JSON (content not retained)"))
                    return
                self.queue.put(value)
        finally:
            self.queue.put(EOFError("App-server closed stdout"))

    def _discard_stderr(self):
        # Startup diagnostics can include configuration values. Retain only size.
        for data in iter(lambda: self.process.stderr.read(8192), b""):
            self.stderr_bytes += len(data)

    def _log(self, direction, value):
        self.event_index += 1
        self.log.write(compact({"index": self.event_index, "utc": utc_now(),
                                "unix_ms": time.time_ns() // 1000000,
                                "user_turn": self.current.get("turn") if self.current else None,
                                "direction": direction, "message": value}) + "\n")
        self.log.flush()

    def send(self, value, log=True):
        if log:
            self._log("out", value)
        self.process.stdin.write((compact(value) + "\n").encode("utf-8"))
        self.process.stdin.flush()

    def _drain_tools(self):
        for future, (rpc_id, record) in list(self.tool_futures.items()):
            if not future.done():
                continue
            response, details = future.result()
            record.update(details)
            self.send({"id": rpc_id, "result": response})
            del self.tool_futures[future]

    def _next(self, deadline):
        while True:
            self._drain_tools()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("App-server operation exceeded its deadline")
            try:
                value = self.queue.get(timeout=min(remaining, 0.1))
            except queue.Empty:
                continue
            if isinstance(value, Exception):
                raise value
            return value

    def _event(self, value, deadline):
        method, params = value.get("method", ""), value.get("params", {})
        # Only thread/inference/tool notifications from the isolated synthetic run
        # are persisted. In particular no legacy session-configured or auth events.
        if method.startswith(("thread/", "turn/", "item/", "rawResponse")) or method == "error":
            self._log("in", value)
        if "id" in value:
            if method == "item/tool/call" and self.current is not None:
                self._start_tool(value, deadline)
            else:
                if self.current is not None:
                    self.current["unexpected_requests"].append({"method": method})
                self.send({"id": value["id"], "error": {
                    "code": -32601, "message": "Only benchmark dynamic application tools are supported"}})
            return
        if self.current is None:
            return
        if params.get("threadId", self.thread_id) != self.thread_id:
            return
        turn_id = self.current.get("turn_id")
        if turn_id and params.get("turnId", turn_id) != turn_id:
            return
        if method == "rawResponse/completed":
            key = (params.get("threadId"), params.get("responseId"))
            duplicate = key in self.seen_responses
            record = {"event_index": self.event_index, "received_utc": utc_now(),
                      "duplicate": duplicate, **params}
            self.current["completions"].append(record)
            if not duplicate:
                self.seen_responses.add(key)
                self.usage_records.append(record)
        elif method == "thread/tokenUsage/updated":
            self.latest_usage = copy.deepcopy(params.get("tokenUsage"))
            self.current["usage_snapshots"].append({"event_index": self.event_index, **params})
        elif method == "thread/compacted" or (method in ("item/started", "item/completed") and
                                                params.get("item", {}).get("type") == "contextCompaction"):
            self.current["compactions"].append({"method": method, "params": params})
        elif method == "item/completed":
            item = params.get("item", {})
            if item.get("type") == "agentMessage":
                self.current["agent_messages"].append(item)
            elif item.get("type") in ("commandExecution", "fileChange", "mcpToolCall", "webSearch"):
                self.current["unexpected_requests"].append({"method": method, "item": item})
        elif method == "item/agentMessage/delta":
            self.current["text_deltas"] += params.get("delta", "")
        elif method == "error":
            self.current["errors"].append(params)

    def rpc(self, method, params, deadline, private=False):
        self.counter += 1
        rpc_id = self.counter
        request = {"id": rpc_id, "method": method, "params": params}
        # Never log config/read. thread/start's complete synthetic tool list is
        # saved separately; keep configuration values out of the wire log.
        if method == "thread/start":
            self._log("out", {"id": rpc_id, "method": method, "params": {
                key: value for key, value in params.items() if key not in ("config", "dynamicTools")},
                "config_keys": sorted(params.get("config", {})),
                "dynamic_tool_count": len(params.get("dynamicTools", []))})
        self.send(request, log=not private and method != "thread/start")
        while True:
            value = self._next(deadline)
            if "method" in value:
                self._event(value, deadline)
                self.pending.append(value)
                continue
            if value.get("id") == rpc_id:
                if "error" in value:
                    if private:
                        raise RuntimeError(f"{method} rejected (configuration details not retained)")
                    raise RpcError(method, value["error"])
                return value.get("result")
            # No other client RPC is in flight. Unknown responses are protocol
            # errors, rather than silently associating them with the current call.
            raise RuntimeError("App-server returned an unexpected RPC response ID")

    def _start_tool(self, request, deadline):
        params = request["params"]
        record = {"call_id": params.get("callId"), "tool": params.get("tool"),
                  "namespace": params.get("namespace"), "turn_id": params.get("turnId"),
                  "arguments_json_bytes": json_bytes(params.get("arguments")),
                  "started_unix_ms": time.time_ns() // 1000000}
        self.current["tool_calls"].append(record)
        arguments = params.get("arguments")
        if isinstance(arguments, dict):
            record["argument_keys"] = sorted(arguments)
            code = arguments.get("code")
            if isinstance(code, str):
                record["code_utf8_bytes"] = len(code.encode("utf-8"))
                record["code_lines"] = len(code.splitlines())
        original = self.aliases.get(params.get("tool"))
        record["original_tool"] = original
        if (params.get("threadId") != self.thread_id or not original or
                params.get("namespace") not in (None, "functions")):
            self.current["unexpected_requests"].append({"method": "item/tool/call", "params": params})
            self.send({"id": request["id"], "result": {"success": False, "contentItems": [
                {"type": "inputText", "text": '{"error":"Unregistered benchmark tool"}'}]}})
            record["success"] = False
            return
        future = self.pool.submit(self._proxy_tool, original, arguments,
                                  self.current["turn"], self.current.get("request_id"),
                                  max(0.1, min(120, deadline - time.monotonic())))
        self.tool_futures[future] = (request["id"], record)

    def _proxy_tool(self, original, arguments, user_turn, request_id, timeout):
        started = time.monotonic()
        details = {}
        try:
            metadata = {"benchmark/turn": user_turn}
            if request_id:
                metadata["benchmark/request_id"] = request_id
            result = self.mcp.request("tools/call", {
                "name": original, "arguments": arguments, "_meta": metadata}, timeout=timeout)
            success = not result.get("isError", False)
            # MCP can duplicate the same result in text and structuredContent.
            # The model receives exactly one structured copy when available.
            if "structuredContent" in result:
                text = compact(result["structuredContent"])
                details["output_source"] = "structuredContent"
            else:
                text = "\n".join(item.get("text", "") for item in result.get("content", [])
                                 if item.get("type") == "text")
                details["output_source"] = "content.text"
        except Exception as error:
            success = False
            text = compact({"error": error.error if isinstance(error, RpcError) else str(error)})
            details["error"] = text
            details["output_source"] = "proxy_error"
        details.update({"success": success, "output_utf8_bytes": len(text.encode("utf-8")),
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
                        "finished_unix_ms": time.time_ns() // 1000000})
        return {"success": success, "contentItems": [{"type": "inputText", "text": text}]}, details

    def turn(self, thread_id, prompt, schema, record, timeout):
        # Notifications observed during initialize/thread/start belong to setup,
        # not to the next user turn. rpc() processes notifications as they arrive;
        # pending is only a second view for detecting an early turn/completed.
        self.pending.clear()
        self.current = record
        deadline = time.monotonic() + timeout
        record.update({"started_utc": utc_now(), "started_unix_ms": time.time_ns() // 1000000,
                       "completions": [], "usage_snapshots": [], "compactions": [], "errors": [],
                       "unexpected_requests": [], "agent_messages": [], "text_deltas": "",
                       "tool_calls": [], "usage_snapshot_before": copy.deepcopy(self.latest_usage)})
        started = time.monotonic()
        try:
            response = self.rpc("turn/start", {"threadId": thread_id,
                "input": [{"type": "text", "text": prompt}], "outputSchema": response_schema(schema)}, deadline)
            record["turn_id"] = response["turn"]["id"]
            record["status"] = response["turn"].get("status")
            completed = response["turn"] if record["status"] in ("failed", "interrupted", "completed") else None
            pending, self.pending = self.pending, []
            while completed is None:
                already_observed = bool(pending)
                value = pending.pop(0) if already_observed else self._next(deadline)
                if value.get("method") == "turn/completed":
                    params = value.get("params", {})
                    if params.get("threadId") == thread_id and params.get("turn", {}).get("id") == record["turn_id"]:
                        completed = params["turn"]
                if not already_observed:
                    self._event(value, deadline)
            record["status"] = completed.get("status")
            record["turn_error"] = completed.get("error")
            while self.tool_futures:
                self._drain_tools()
                if time.monotonic() >= deadline:
                    raise TimeoutError("Tool callback did not finish before turn deadline")
                if self.tool_futures:
                    time.sleep(0.01)
            messages = record["agent_messages"]
            final = [item for item in messages if item.get("phase") == "final_answer"]
            record["answer_text"] = "\n".join(item.get("text", "") for item in (final or messages))
            if not record["answer_text"]:
                record["answer_text"] = record["text_deltas"]
            try:
                record["answer"] = json.loads(record["answer_text"])
            except ValueError as error:
                record["answer"] = None
                record["answer_parse_error"] = str(error)
        except Exception as error:
            record["status"] = "timeout" if isinstance(error, TimeoutError) else "runner_error"
            record["error"] = str(error)
            if isinstance(error, RpcError):
                record["rpc_error"] = error.error
            if isinstance(error, TimeoutError) and record.get("turn_id"):
                self.counter += 1
                try:
                    self.send({"id": self.counter, "method": "turn/interrupt", "params": {
                        "threadId": thread_id, "turnId": record["turn_id"]}})
                except (OSError, ValueError):
                    pass
        finally:
            record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
            record["finished_unix_ms"] = time.time_ns() // 1000000
            record["finished_utc"] = utc_now()
            record.pop("text_deltas", None)
            record["usage_snapshot_after"] = copy.deepcopy(self.latest_usage)
            summarize_usage(record, self.usage_records)
            self.current = None

    def close(self):
        stop_owned(self.process)
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.reader.join(timeout=2)
        self.stderr_reader.join(timeout=2)
        self.log.close()


def sum_usage(records):
    usages = [entry.get("usage") for entry in records if isinstance(entry.get("usage"), dict)]
    if not usages:
        return None
    result = {key: sum(usage.get(key, 0) for usage in usages) for key in TOKEN_KEYS}
    result["uncachedInputTokens"] = result["inputTokens"] - result["cachedInputTokens"]
    return result


def summarize_usage(record, all_completions):
    unique = [entry for entry in record["completions"] if not entry["duplicate"]]
    record["first_completion"] = unique[0] if unique else None
    record["first_input_tokens"] = (unique[0].get("usage") or {}).get("inputTokens") if unique else None
    record["measured_usage"] = sum_usage(unique)
    record["measured_cumulative_usage"] = sum_usage(all_completions)
    record["usage_status"] = ("unknown" if not unique or not any(entry.get("usage") for entry in unique)
                              else "complete" if all(entry.get("usage") for entry in unique) else "partial")
    record["usage_source"] = "rawResponse/completed.usage; unique (threadId,responseId) only"
    before, after = record["usage_snapshot_before"], record["usage_snapshot_after"]
    if isinstance(after, dict):
        record["model_context_window"] = after.get("modelContextWindow")
        old = before.get("total", {}) if isinstance(before, dict) else {}
        record["snapshot_total_delta"] = {key: after.get("total", {}).get(key, 0) - old.get(key, 0)
                                           for key in TOKEN_KEYS}
        # Overflow may fill totalTokens to the context window while every actual
        # usage field is zero. Such a snapshot is never a measured completion.
        record["snapshot_may_be_synthetic"] = (after.get("total", {}).get("totalTokens") ==
            after.get("modelContextWindow") and not after.get("total", {}).get("inputTokens") and
            not after.get("total", {}).get("outputTokens"))
    calls = record["tool_calls"]
    record["tool_statistics"] = {
        "calls": len(calls), "successes": sum(call.get("success") is True for call in calls),
        "errors": sum(call.get("success") is False for call in calls),
        "arguments_json_bytes": sum(call["arguments_json_bytes"] for call in calls),
        "output_utf8_bytes": sum(call.get("output_utf8_bytes", 0) for call in calls),
        "by_tool": {name: sum(call.get("original_tool") == name for call in calls)
                    for name in sorted({call["original_tool"] for call in calls if call.get("original_tool")})}}


def audit_summary(events):
    result = {"requests": len(events), "errors": sum(event.get("status") == "error" for event in events),
              "request_json_bytes": sum(event.get("request_json_bytes", 0) for event in events),
              "response_json_bytes": sum(event.get("response_json_bytes", 0) for event in events),
              "native_calls_observed": sum(event.get("native_calls_observed", 0) for event in events),
              "native_calls_by_request_id": {}, "sequences": [event["sequence"] for event in events]}
    for event in events:
        for request_id, calls in event.get("native_calls_by_request_id", {}).items():
            target = result["native_calls_by_request_id"].setdefault(request_id, {})
            for name, count in calls.items():
                target[name] = target.get(name, 0) + count
    return result


def attach_live_audit(folder, record):
    events = read_jsonl(folder / "audit.jsonl")
    selected = [event for event in events if event.get("parent_turn") == record["turn"] or (
        event.get("parent_turn") is None and
        record["started_unix_ms"] <= event.get("started_unix_ms", -1) <= record["finished_unix_ms"])]
    record["mcp_delta"] = audit_summary(selected)
    record["audit_correlation"] = "parent turn/request metadata; wall-clock interval only for untagged calls"


def trace_events(folder):
    events = []
    for path in (folder / "traces").glob("**/trace.jsonl"):
        for event in read_jsonl(path):
            events.append((event.get("wall_time_unix_ms", 0), event.get("seq", 0), path, event))
    return sorted(events, key=lambda entry: (entry[0], entry[1]))


def trace_reference(trace_path, reference):
    if not isinstance(reference, dict) or not isinstance(reference.get("path"), str):
        return None
    path = (trace_path.parent / reference["path"]).resolve()
    if not path.is_relative_to(trace_path.parent.resolve()):
        return None
    return path


def classify_first_input(folder, record):
    """A pre-turn compaction is billable, but is not the first normal sampling."""
    inference_ids = []
    for _, _, path, event in trace_events(folder):
        payload = event.get("payload", {})
        turn_id = event.get("codex_turn_id") or payload.get("codex_turn_id")
        if payload.get("type") != "inference_completed" or turn_id != record.get("turn_id"):
            continue
        response_id = payload.get("response_id")
        if not response_id:
            referenced = trace_reference(path, payload.get("response_payload"))
            if referenced and referenced.exists():
                response_id = read_json(referenced).get("response_id")
        if response_id:
            inference_ids.append(response_id)
    if inference_ids:
        by_response = {entry.get("responseId"): entry for entry in record["completions"] if not entry["duplicate"]}
        for entry in record["completions"]:
            entry["normal_inference"] = entry.get("responseId") in inference_ids
        first = by_response.get(inference_ids[0])
        record["first_normal_completion"] = first
        record["first_input_tokens"] = (first.get("usage") or {}).get("inputTokens") if first else None
        record["first_input_source"] = "first native trace inference_completed responseId matched to rawResponse/completed"
    else:
        record["first_normal_completion"] = None
        record["first_input_source"] = "first raw completion; no trace normal-inference match"
        if record["compactions"]:
            record["first_input_tokens"] = None
            record["first_input_source"] = "unknown: compaction occurred and no normal-inference trace match exists"


def trace_catalogue_audit(folder, dynamic_tools):
    """Check the first native inference request, including Responses Lite tools."""
    expected = {tool["name"]: tool["description"] for tool in dynamic_tools}
    for _, _, trace_path, event in trace_events(folder):
        payload = event.get("payload", {})
        if payload.get("type") != "inference_started":
            continue
        path = trace_reference(trace_path, payload.get("request_payload"))
        if path is None or not path.is_file():
            return {"status": "unverified", "reason": "First native inference request payload is missing",
                    "expected_tool_count": len(expected)}
        value = read_json(path)
        found, deferred, other = {}, [], []

        def visit_tools(definitions):
            if not isinstance(definitions, list):
                return
            for node in definitions:
                if not isinstance(node, dict):
                    continue
                if node.get("type") == "namespace":
                    visit_tools(node.get("tools"))
                    continue
                name = node.get("name", "")
                alias = name.removeprefix("functions.") if isinstance(name, str) else ""
                if alias in expected and node.get("description") == expected[alias]:
                    found[alias] = node
                    if node.get("defer_loading") or node.get("deferLoading"):
                        deferred.append(alias)
                else:
                    other.append(name)

        visit_tools(value.get("tools"))
        for item in value.get("input", []):
            if isinstance(item, dict) and item.get("type") == "additional_tools":
                visit_tools(item.get("tools"))
        missing = sorted(set(expected) - set(found))
        return {"status": "verified" if not missing and not deferred else "failed",
                "payload": str(path.relative_to(folder.resolve())), "payload_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "expected_tool_count": len(expected), "observed_tool_count": len(found),
                "missing_count": len(missing), "missing_names_sample": missing[:20],
                "deferred_count": len(deferred), "deferred_names_sample": deferred[:20],
                "other_wire_tool_names": other}
    return {"status": "unverified", "reason": "No native inference_started trace found",
            "expected_tool_count": len(expected)}


def validate_final_audit(record, stats):
    native = stats.get("native_registry", {}).get("by_request_id", {})
    selections = stats.get("selection", {}).get("by_request_id", {})
    requested = {turn["request_id"] for turn in record["turns"] if turn.get("request_id")}
    record["unexpected_native_request_ids"] = sorted(set(native) - requested)
    for turn in record["turns"]:
        if turn["turn"] == 0:
            turn["native_calls_correct"] = not turn.get("mcp_delta", {}).get("native_calls_observed", 0)
            turn["mutation_correct"] = turn["native_calls_correct"]
        else:
            request_id = turn["request_id"]
            observed = native.get(request_id, {})
            turn["native_calls_for_request"] = observed
            required = turn.get("required_native_calls", {})
            turn["native_calls_correct"] = all(observed.get(name, 0) >= count for name, count in required.items())
            selection = selections.get(request_id, {})
            turn["selection_audit"] = selection
            expected_mutations = turn["expected_mutations"]
            attempts = selection.get("mutation_attempts", 0)
            turn["mutation_correct"] = (attempts == expected_mutations and
                                         (not expected_mutations or selection.get("matches_oracle", False)))
            correlated = turn.get("mcp_delta", {}).get("native_calls_by_request_id", {})
            turn["only_current_request_used"] = set(correlated) <= {request_id}
        turn["success"] = (turn.get("status") == "completed" and turn.get("answer_correct", False)
            and turn.get("native_calls_correct", False) and turn.get("mutation_correct", False)
            and turn.get("only_current_request_used", True) and not turn["unexpected_requests"]
            and turn["usage_status"] == "complete" and
            (turn["turn"] != 0 or not turn["tool_calls"]))


class Progress:
    def __init__(self, root):
        self.root, self.lock, self.records = root, threading.Lock(), {}

    def update(self, record):
        snapshot = copy.deepcopy(record)
        with self.lock:
            self.records[record["mode"]] = snapshot
            write_json(self.root / "results.json", list(self.records.values()))
            write_json(self.root / record["mode"] / "result.json", snapshot)


def execute_mode(args, mode, progress):
    folder = args.output / mode
    workspace = folder / "workspace"
    workspace.mkdir(parents=True, exist_ok=False)
    record = {"mode": mode, "status": "starting", "started_utc": utc_now(), "turns": [],
              "expected_business_turns": 0 if args.startup_only else args.turns,
              "fresh_thread": True, "same_thread_for_all_turns": True,
              "history_submission": "only the new user message; no resume, replay or new per-turn process",
              "measured_usage": None, "success": False}
    progress.update(record)
    server, app = None, None
    with (folder / "fixture.stdout.txt").open("wb") as stdout, (folder / "fixture.stderr.txt").open("wb") as stderr:
        try:
            server = subprocess.Popen([str(args.fixture), "--mode", mode, "--tools", str(args.tools),
                "--page-size", str(args.page_size), "--sequence", "--output", str(folder)],
                stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            deadline = time.monotonic() + 30
            while not (folder / "ready.json").exists():
                if server.poll() is not None:
                    raise RuntimeError(f"Fixture exited {server.returncode} before readiness")
                if time.monotonic() > deadline:
                    raise TimeoutError("Fixture did not become ready")
                time.sleep(0.05)
            ready = read_json(folder / "ready.json")
            oracle = read_json(folder / "oracle.json")
            if ready.get("native_tool_count") != args.tools or not ready.get("sequence_enabled"):
                raise RuntimeError("Fixture native catalogue size or sequence mode differs from the requested condition")
            sequence = oracle.get("sequence", [])[:record["expected_business_turns"]]
            if len(sequence) != record["expected_business_turns"]:
                raise RuntimeError("Oracle does not contain every requested business turn")
            mcp = McpClient(ready["endpoint"], min(args.turn_timeout, 120))
            tools, pages, initialization = mcp.catalogue()
            if len(tools) != ready.get("exposed_tool_count") or (mode == "direct" and len(tools) != args.tools):
                raise RuntimeError("Incomplete exposed tools/list catalogue; refusing to run a truncated condition")
            aliases, dynamic_tools = {}, []
            for tool in tools:
                original = tool["name"]
                alias = original.replace(".", "_")
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", alias) or alias in aliases:
                    raise RuntimeError(f"Invalid or colliding exact dynamic-tool alias: {alias!r}")
                aliases[alias] = original
                dynamic_tools.append({"type": "function", "name": alias, "deferLoading": False,
                    "description": f'[{original}] {tool.get("description", "")}', "inputSchema": tool["inputSchema"]})
            write_json(folder / "exposed-tools.json", tools)
            write_json(folder / "dynamic-tools.json", dynamic_tools)
            record["catalogue"] = {"native_tool_count": args.tools, "exposed_tool_count": len(tools),
                "all_pages_retrieved": True, "pages": pages, "protocol": initialization.get("protocolVersion"),
                "dynamic_tool_count": len(dynamic_tools), "defer_loading_count": 0,
                "dynamic_json_bytes": json_bytes(dynamic_tools),
                "dynamic_sha256": hashlib.sha256(compact(dynamic_tools).encode("utf-8")).hexdigest(),
                "alias_rule": "original.replace('.', '_'); no hashing, filtering or truncation"}
            record["bootstrap_mcp"] = audit_summary(read_jsonl(folder / "audit.jsonl"))
            app = AppServer(args.codex, workspace, folder)
            app.mcp, app.aliases = mcp, aliases
            app.rpc("initialize", {"clientInfo": {"name": "cymcp_longitudinal", "version": "1"},
                    "capabilities": {"experimentalApi": True}}, time.monotonic() + 30)
            app.send({"method": "initialized", "params": {}})
            # Read names only, disable all configured native MCP connections, then
            # drop the response. No token, URL, environment value or config layer
            # is logged, copied, or written to disk by this runner.
            config_response = app.rpc("config/read", {"cwd": str(workspace), "includeLayers": False},
                                      time.monotonic() + 30, private=True)
            names = sorted((config_response.get("config", {}).get("mcp_servers") or {}).keys())
            del config_response
            config = copy.deepcopy(DEFAULT_CONFIG)
            config.update(args.config)
            config["mcp_servers"] = {name: {"enabled": False} for name in names}
            record["disabled_native_mcp_server_names"] = names
            result = app.rpc("thread/start", {"cwd": str(workspace), "approvalPolicy": "never",
                "sandbox": "read-only", "ephemeral": True, "experimentalRawEvents": True,
                "config": config, "developerInstructions": DEVELOPER_INSTRUCTIONS,
                "dynamicTools": dynamic_tools}, time.monotonic() + 60)
            thread_id = result["thread"]["id"]
            app.thread_id = thread_id
            record.update({"thread_id": thread_id, "model": result.get("model"),
                           "model_provider": result.get("modelProvider"), "status": "running"})
            if result.get("instructionSources"):
                raise RuntimeError("Unexpected filesystem instruction sources were loaded into the isolated thread")
            startup = {"turn": 0, "kind": "startup", "expected": {"ready": True}}
            work = [(startup, STARTUP_PROMPT, STARTUP_SCHEMA)]
            work.extend(({key: value for key, value in entry.items() if key not in ("prompt", "output_schema", "parent_only_source")},
                         entry["prompt"], entry["output_schema"]) for entry in sequence)
            for turn_record, prompt, schema in work:
                record["turns"].append(turn_record)
                write_json(folder / f'turn-{turn_record["turn"]:02d}-input.json', {"prompt": prompt, "output_schema": schema})
                app.turn(thread_id, prompt, schema, turn_record, args.turn_timeout)
                classify_first_input(folder, turn_record)
                turn_record["answer_correct"] = turn_record.get("answer") == turn_record["expected"]
                attach_live_audit(folder, turn_record)
                record["measured_usage"] = sum_usage(app.usage_records)
                record["completed_business_turns"] = sum(turn["turn"] != 0 and turn.get("status") == "completed"
                                                          for turn in record["turns"])
                if turn_record["turn"] == 0:
                    record["native_inference_catalogue"] = trace_catalogue_audit(folder, dynamic_tools)
                progress.update(record)
                print(compact({"mode": mode, "turn": turn_record["turn"], "status": turn_record["status"],
                               "answer_correct": turn_record["answer_correct"], "usage_status": turn_record["usage_status"],
                               "first_input_tokens": turn_record["first_input_tokens"]}), flush=True)
                if record["native_inference_catalogue"]["status"] == "failed":
                    record["abort_reason"] = "Native inference catalogue was truncated or deferred"
                    break
                if turn_record["turn"] == 0 and (turn_record["status"] != "completed" or not turn_record["answer_correct"]):
                    record["abort_reason"] = "Startup failed; exact backend error retained; no catalogue reduction attempted"
                    break
                if turn_record["status"] in ("timeout", "runner_error", "interrupted"):
                    record["abort_reason"] = "Cannot safely continue the same native thread after a transport failure or interrupt"
                    break
            record["status"] = "finished"
        except Exception as error:
            record["status"] = "runner_error"
            record["error"] = str(error)
            if isinstance(error, RpcError):
                record["rpc_error"] = error.error
        finally:
            if app is not None:
                app.close()
                record["app_server_exit_code"] = app.process.returncode
                record["app_server_stderr_bytes_discarded"] = app.stderr_bytes
            stop_owned(server, b"stop\n")
            record["fixture_exit_code"] = server.returncode if server else None
    if (folder / "stats.json").exists():
        stats = read_json(folder / "stats.json")
        record["mcp_final"] = {key: value for key, value in stats.get("mcp", {}).items() if key != "events"}
        record["native_registry_final"] = stats.get("native_registry", {})
        record["selection_final"] = stats.get("selection", {})
        validate_final_audit(record, stats)
    record["turns_not_attempted"] = max(0, record["expected_business_turns"] + 1 - len(record["turns"]))
    record["success"] = (record["status"] == "finished" and not record["turns_not_attempted"] and
        all(turn.get("success", False) for turn in record["turns"]) and bool(record["turns"]) and
        not record.get("unexpected_native_request_ids") and record.get("fixture_exit_code") == 0 and
        record.get("native_inference_catalogue", {}).get("status") == "verified" and
        not record.get("mcp_final", {}).get("audit_write_errors", 0))
    record["finished_utc"] = utc_now()
    progress.update(record)
    return record


def config_entry(value):
    key, separator, raw = value.partition("=")
    if not separator or not key:
        raise argparse.ArgumentTypeError("Expected KEY=JSON (for example features.code_mode={...})")
    try:
        return key, json.loads(raw)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"Invalid JSON for {key}: {error}") from error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--codex", type=Path, default=DEFAULT_CODEX)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--modes", nargs="+", choices=("direct", "gateway", "code"), default=["direct", "gateway", "code"])
    parser.add_argument("--turns", type=int, default=40, help="Business requests after readiness (0..40)")
    parser.add_argument("--tools", type=int, default=10000, help="Native operation catalogue size (3..10000)")
    parser.add_argument("--page-size", type=int, default=1000)
    parser.add_argument("--parallel", type=int, default=3)
    parser.add_argument("--turn-timeout", type=float, default=600)
    parser.add_argument("--startup-only", action="store_true", help="Measure turn zero without any business requests")
    parser.add_argument("--config", action="append", type=config_entry, default=[], metavar="KEY=JSON",
                        help="Additional thread/start config override; repeatable, values are not logged")
    args = parser.parse_args(argv)
    if not (0 <= args.turns <= 40 and 3 <= args.tools <= 10000 and 1 <= args.parallel <= 3 and
            1 <= args.page_size <= 1000 and 1 <= args.turn_timeout <= 3600):
        parser.error("Require turns 0..40, tools 3..10000, parallel 1..3, page-size 1..1000, timeout 1..3600 seconds")
    if len(set(args.modes)) != len(args.modes):
        parser.error("Each mode may appear only once")
    args.config = dict(args.config)
    args.fixture, args.codex, args.output = args.fixture.resolve(), args.codex.resolve(), args.output.resolve()
    if not args.fixture.is_file() or not args.codex.is_file():
        parser.error("Both --fixture and --codex must point to existing executables")
    args.output.mkdir(parents=True, exist_ok=False)
    version = subprocess.run([str(args.codex), "--version"], capture_output=True, text=True, timeout=15,
                             check=True, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0).stdout.strip()
    manifest = {"schema_version": 1, "started_utc": utc_now(), "codex_version": version,
        "modes": args.modes, "turns": 0 if args.startup_only else args.turns, "tools": args.tools,
        "parallel": args.parallel, "turn_timeout_seconds": args.turn_timeout,
        "model_selection": "native configured/default Codex model; no model override",
        "session": "one app-server and one ephemeral native thread per mode; startup plus new messages only",
        "transport": "controlled loopback HTTP legacy MCP 2025-11-25; complete tools/list pagination; dynamic tools",
        "default_config": DEFAULT_CONFIG, "additional_config_keys": sorted(args.config),
        "developer_instructions": DEVELOPER_INSTRUCTIONS,
        "credential_handling": "native Codex authentication; config/read names extracted in memory only; stderr discarded",
        "token_measurement": "exact non-null rawResponse/completed.usage, deduplicated by threadId/responseId; no byte estimates",
        "snapshot_warning": "thread/tokenUsage/updated snapshots are secondary; context-overflow totals can be synthetic",
        "mcp_measurement": "fixture audit compact UTF-8 JSON bytes; HTTP framing excluded; per-turn correlation metadata",
        "success_requires_native_catalogue_verification": True}
    write_json(args.output / "manifest.json", manifest)
    progress = Progress(args.output)
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.parallel) as pool:
        jobs = {pool.submit(execute_mode, args, mode, progress): mode for mode in args.modes}
        for future in concurrent.futures.as_completed(jobs):
            results.append(future.result())
    manifest.update({"finished_utc": utc_now(), "run_count": len(results),
                     "success_count": sum(result["success"] for result in results),
                     "unique_thread_count": len({result["thread_id"] for result in results if result.get("thread_id")})})
    write_json(args.output / "manifest.json", manifest)
    print(compact({"finished": len(results), "passed": manifest["success_count"], "output": str(args.output)}), flush=True)
    return 0 if manifest["success_count"] == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
