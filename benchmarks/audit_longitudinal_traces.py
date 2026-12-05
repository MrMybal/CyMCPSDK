"""Audit native Codex inference traces without estimating tokens or sampling a model.

Usage: python benchmarks/audit_longitudinal_traces.py RUN_DIRECTORY --output REPORT.json
       [--expected-tools exposed-tools.json]

The report contains requests, deduplicated catalogue fingerprints, exact reported
usage and separate compaction evidence. Descriptions, schemas, message contents,
configuration and authentication values are never copied into the report.
Without --expected-tools, each bundle uses its nearest exposed-tools.json, if any.
Raw trace payloads are read in place and never rewritten.
"""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys


TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
              "output_tokens", "reasoning_output_tokens", "total_tokens")
CAMEL_KEYS = ("inputTokens", "cachedInputTokens", "cacheWriteInputTokens",
              "outputTokens", "reasoningOutputTokens", "totalTokens")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def fingerprint(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def load_json(path):
    return json.loads(path.read_bytes().decode("utf-8-sig"))


def relative(path, root):
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name


def read_events(path, root, issues):
    try:
        with path.open(encoding="utf-8-sig") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError()
                except (ValueError, UnicodeError):
                    issues.append({"code": "invalid_event_json", "file": relative(path, root),
                                   "line": line_number})
                    continue
                yield event
    except (OSError, UnicodeError):
        issues.append({"code": "unreadable_event_file", "file": relative(path, root)})


def payload(bundle, reference, root, issues):
    """Follow only bundle-local references; never inspect arbitrary filesystem paths."""
    if not isinstance(reference, dict) or not isinstance(reference.get("path"), str):
        issues.append({"code": "missing_payload_reference", "bundle": relative(bundle, root)})
        return None, None
    path = (bundle / reference["path"]).resolve()
    try:
        path.relative_to(bundle.resolve())
    except ValueError:
        issues.append({"code": "payload_outside_bundle", "bundle": relative(bundle, root)})
        return None, None
    try:
        raw = path.read_bytes()
        evidence = {"path": relative(path, root), "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest()}
        return json.loads(raw.decode("utf-8-sig")), evidence
    except (OSError, ValueError, UnicodeError):
        issues.append({"code": "unreadable_payload", "file": relative(path, root)})
        return None, None


def unwrap_request(value):
    if not isinstance(value, dict):
        return {}
    # Current Codex uses a flat request; accept common websocket envelopes too.
    for key in ("request", "response"):
        inner = value.get(key)
        if isinstance(inner, dict) and ("input" in inner or "tools" in inner):
            return inner
    return value


def tool_definitions(request):
    """Extract declarations only, never similarly shaped tool arguments/messages."""
    roots = []
    if isinstance(request.get("tools"), list):
        roots.extend(request["tools"])
    items = request.get("input", [])
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and item.get("type") == "additional_tools":
                if isinstance(item.get("tools"), list):
                    roots.extend(item["tools"])
    result = []

    def visit(tool, namespace=None):
        if not isinstance(tool, dict):
            return
        if tool.get("type") == "namespace":
            for child in tool.get("tools", []):
                visit(child, tool.get("name"))
            return
        if tool.get("type") not in ("function", "custom"):
            return
        definition = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name, description = definition.get("name"), definition.get("description")
        if not isinstance(name, str):
            return
        schema_key = next((key for key in ("parameters", "inputSchema", "input_schema", "format")
                           if key in definition), None)
        result.append({"namespace": namespace or definition.get("namespace") or "functions",
                       "name": name, "type": tool["type"],
                       "description": description if isinstance(description, str) else None,
                       "schema": definition.get(schema_key) if schema_key else None,
                       "schema_present": schema_key is not None,
                       "defer_loading": definition.get("defer_loading",
                                                       definition.get("deferLoading")) is True})

    for tool in roots:
        visit(tool)
    return result


def expected_tools(path):
    value = load_json(path)
    tools = value.get("tools") if isinstance(value, dict) else value
    if not isinstance(tools, list):
        raise ValueError("Expected catalogue must be an array or an object with a tools array")
    result = {}
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            raise ValueError("Expected catalogue contains an invalid tool definition")
        original = tool["name"]
        description = tool.get("description", "")
        if not isinstance(description, str):
            raise ValueError("Expected catalogue has a non-string description")
        # Also accept the runner's already-normalized dynamic-tools.json.
        if tool.get("type") == "function" and description.startswith("["):
            candidate, separator, _ = description[1:].partition("] ")
            if separator and candidate.replace(".", "_") == original:
                original = candidate
                expected_description = description
            else:
                expected_description = f"[{original}] {description}"
        else:
            expected_description = f"[{original}] {description}"
        alias = original.replace(".", "_")
        if alias in result:
            raise ValueError("Expected catalogue contains colliding aliases")
        schema_key = next((key for key in ("inputSchema", "parameters", "input_schema") if key in tool), None)
        if schema_key is None:
            raise ValueError("Expected catalogue omitted an input schema")
        result[alias] = {"original": original, "description": expected_description,
                         "schema": tool[schema_key]}
    return result


def catalogue(definitions, catalogues):
    metadata = []
    for tool in definitions:
        description = tool["description"]
        metadata.append({key: tool[key] for key in ("namespace", "name", "type", "schema_present", "defer_loading")})
        metadata[-1].update({
            "description_present": description is not None,
            "description_utf8_bytes": len(description.encode("utf-8")) if description is not None else None,
            "description_sha256": hashlib.sha256(description.encode("utf-8")).hexdigest() if description is not None else None,
            "schema_json_bytes": len(canonical(tool["schema"])) if tool["schema_present"] else None,
            "schema_sha256": fingerprint(tool["schema"]) if tool["schema_present"] else None})
    metadata.sort(key=lambda tool: (tool["namespace"], tool["name"], tool["description_sha256"] or ""))
    digest = fingerprint(metadata)
    if digest not in catalogues:
        identities = Counter((tool["namespace"], tool["name"]) for tool in metadata)
        catalogues[digest] = {"tool_count": len(metadata),
            "unique_name_count": len({tool["name"] for tool in metadata}),
            "defer_loading_true_count": sum(tool["defer_loading"] for tool in metadata),
            "description_present_count": sum(tool["description_present"] for tool in metadata),
            "schema_present_count": sum(tool["schema_present"] for tool in metadata),
            "duplicate_identities": [{"namespace": namespace, "name": name, "count": count}
                for (namespace, name), count in sorted(identities.items()) if count > 1],
            "definitions": metadata}
    return digest


def normalize_object_properties(schema):
    """Normalize only an omitted properties map on explicit object schemas.

    Visit schema-valued keywords, not instance values such as const, enum,
    default or examples. Every constraint and every explicit value is retained.
    """
    if not isinstance(schema, dict):
        return schema
    result = dict(schema)
    maps = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")
    singles = ("additionalProperties", "additionalItems", "unevaluatedProperties",
               "unevaluatedItems", "contains", "propertyNames", "not", "if", "then",
               "else", "contentSchema")
    arrays = ("allOf", "anyOf", "oneOf", "prefixItems")
    for key in maps:
        if isinstance(schema.get(key), dict):
            result[key] = {name: normalize_object_properties(value) for name, value in schema[key].items()}
    for key in singles:
        if key in schema:
            result[key] = normalize_object_properties(schema[key])
    for key in (*arrays, "items"):
        value = schema.get(key)
        if isinstance(value, list):
            result[key] = [normalize_object_properties(item) for item in value]
        elif key == "items" and key in schema:
            result[key] = normalize_object_properties(value)
    if isinstance(schema.get("dependencies"), dict):
        result["dependencies"] = {name: normalize_object_properties(value)
                                  for name, value in schema["dependencies"].items()}
    if schema.get("type") == "object" and "properties" not in schema:
        result["properties"] = {}
    return result


def compare(definitions, expected):
    if expected is None:
        return None
    names = {tool["name"] for tool in definitions}
    by_name = {}
    for tool in definitions:
        by_name.setdefault(tool["name"], []).append(tool)
    common = names & expected.keys()
    missing, extras = sorted(expected.keys() - names), sorted(names - expected.keys())
    descriptions, schemas, deferred, duplicates = [], [], [], []
    raw_schema_mismatches, representation_changes = [], []
    for name in sorted(common):
        matches = by_name[name]
        if len(matches) != 1:
            duplicates.append(name)
        # Native model guidance can prepend text, but the complete source
        # description with [original] must remain an exact intact suffix.
        if not any(tool["description"] is not None and
                   tool["description"].endswith(expected[name]["description"]) for tool in matches):
            descriptions.append(name)
        expected_schema = expected[name]["schema"]
        raw_equal = any(tool["schema_present"] and canonical(tool["schema"]) == canonical(expected_schema)
                        for tool in matches)
        normalized_schema = normalize_object_properties(expected_schema)
        equivalent = any(tool["schema_present"] and canonical(normalize_object_properties(tool["schema"])) ==
                         canonical(normalized_schema) for tool in matches)
        if not raw_equal:
            raw_schema_mismatches.append(name)
        if not equivalent:
            schemas.append(name)
        elif not raw_equal:
            representation_changes.append({"name": name, "raw_schema_equality": False,
                "normalized_equivalence": True, "expected_schema_sha256": fingerprint(expected_schema),
                "observed_schema_sha256": sorted({fingerprint(tool["schema"]) for tool in matches if tool["schema_present"]}),
                "normalized_schema_sha256": fingerprint(normalized_schema)})
        if any(tool["defer_loading"] for tool in matches):
            deferred.append(name)
    passed = not (missing or descriptions or schemas or deferred or duplicates)
    return {"status": "passed" if passed else "failed", "expected_tool_count": len(expected),
            "matched_name_count": len(common), "missing_names": missing, "extra_names": extras,
            "complete_expected_description_count": len(common) - len(descriptions),
            "complete_expected_schema_count": len(common) - len(schemas),
            "description_mismatch_names": descriptions, "schema_mismatch_names": schemas,
            "raw_schema_equality": not (missing or raw_schema_mismatches),
            "normalized_equivalence": not (missing or schemas),
            "raw_schema_mismatch_names": raw_schema_mismatches,
            "schema_representation_changed_names": [change["name"] for change in representation_changes],
            "schema_representation_changes": representation_changes,
            "deferred_expected_names": deferred, "duplicate_expected_names": duplicates,
            "complete_expected_catalogue_present": passed}


def input_metrics(request):
    value = request.get("input", [])
    items = value if isinstance(value, list) else []

    def text_chars(item):
        if isinstance(item, str):
            return len(item)
        if isinstance(item, list):
            return sum(text_chars(child) for child in item)
        if isinstance(item, dict):
            # Textual input content only; schemas and metadata have their own sizes.
            return sum(len(child) for key, child in item.items()
                       if key in ("text", "input_text", "instructions") and isinstance(child, str)) + sum(
                text_chars(item[key]) for key in ("content",) if key in item)
        return 0

    messages = [item for item in items if isinstance(item, dict) and
                (item.get("type") == "message" or ("role" in item and "content" in item))]
    return {"parsed_input_message_count": len(messages),
            "input_item_count": len(items),
            "input_item_types": dict(sorted(Counter(item.get("type", "message" if "role" in item else "unknown")
                if isinstance(item, dict) else type(item).__name__ for item in items).items())),
            "input_chars": len(canonical(value).decode("utf-8")),
            "input_message_text_chars": sum(text_chars(message) for message in messages),
            "input_json_bytes": len(canonical(value)),
            "top_level_instructions_chars": len(request.get("instructions", ""))
                if isinstance(request.get("instructions"), str) else 0}


def usage(value):
    if not isinstance(value, dict):
        return None
    if not any(isinstance(value.get(snake, value.get(camel)), int) and
               not isinstance(value.get(snake, value.get(camel)), bool)
               for snake, camel in zip(TOKEN_KEYS, CAMEL_KEYS)):
        return None
    result = {}
    for snake, camel in zip(TOKEN_KEYS, CAMEL_KEYS):
        number = value.get(snake, value.get(camel, 0 if snake == "cache_write_input_tokens" else None))
        result[snake] = number if isinstance(number, int) and not isinstance(number, bool) and number >= 0 else None
    if not any(number is not None for number in result.values()):
        return None
    result["uncached_input_tokens"] = (result["input_tokens"] - result["cached_input_tokens"]
        if result["input_tokens"] is not None and result["cached_input_tokens"] is not None else None)
    return result


def sum_usage(records):
    values = [record["usage"] for record in records if record.get("usage") is not None]
    if not values:
        return None
    return {key: sum(value[key] for value in values) if all(value.get(key) is not None for value in values) else None
            for key in (*TOKEN_KEYS, "uncached_input_tokens")}


def runner_usage(path, root, issues):
    records, active, seen = [], set(), set()
    for event in read_events(path, root, issues):
        message = event.get("message", event)
        if not isinstance(message, dict) or event.get("direction", "in") != "in":
            continue
        params = message.get("params")
        if not isinstance(params, dict):
            continue
        thread = params.get("threadId")
        if message.get("method") in ("item/started", "item/completed"):
            item = params.get("item", {})
            if isinstance(item, dict) and item.get("type") == "contextCompaction":
                if message["method"] == "item/started":
                    active.add(thread)
                else:
                    active.discard(thread)
        if message.get("method") != "rawResponse/completed":
            continue
        response = params.get("responseId")
        if not isinstance(response, str) or not response:
            issues.append({"code": "raw_usage_missing_response_id", "file": relative(path, root)})
            continue
        identity = (thread, response)
        if identity in seen:
            continue
        seen.add(identity)
        records.append({"source": relative(path, root), "event_index": event.get("index"),
            "thread_id": thread, "turn_id": params.get("turnId"), "response_id": response,
            "usage": usage(params.get("usage")),
            "classification": "compaction" if thread in active else "unmatched_upstream_completion"})
    return records


def nearest_catalogue(bundle, root):
    directory = bundle
    while True:
        candidate = directory / "exposed-tools.json"
        if candidate.is_file():
            return candidate
        if directory == root or directory.parent == directory:
            return None
        directory = directory.parent


def audit(root, expected_path=None):
    root = root.resolve()
    issues, requests, compactions, catalogues, expected_cache = [], [], [], {}, {}
    raw_records = []
    for path in sorted(root.rglob("events.jsonl")):
        raw_records.extend(runner_usage(path, root, issues))
    # These are process/session identifiers for correlation, never auth credentials.
    raw_by_id = {(row["thread_id"], row["response_id"]): row for row in raw_records}
    raw_records = list(raw_by_id.values())
    trace_paths = sorted(root.rglob("trace*.jsonl"))
    for trace in trace_paths:
        bundle = trace.parent.resolve()
        expectation = expected_path or nearest_catalogue(bundle, root)
        expected = None
        if expectation is not None:
            expectation = expectation.resolve()
            if expectation not in expected_cache:
                expected_cache[expectation] = expected_tools(expectation)
            expected = expected_cache[expectation]
        events = list(read_events(trace, root, issues))
        by_call, by_response, definition_cache = {}, {}, {}
        for event in events:
            data = event.get("payload", {})
            if not isinstance(data, dict):
                continue
            kind = data.get("type", "")
            if kind.startswith("compaction_"):
                row = {"trace": relative(trace, root), "seq": event.get("seq"), "type": kind,
                    "thread_id": event.get("thread_id") or data.get("thread_id"),
                    "turn_id": event.get("codex_turn_id") or data.get("codex_turn_id"),
                    "compaction_id": data.get("compaction_id"), "token_usage_in_payload": False}
                for reference in ("request_payload", "response_payload", "checkpoint_payload"):
                    if reference in data:
                        value, evidence = payload(bundle, data[reference], root, issues)
                        row[reference] = evidence
                        if isinstance(value, dict):
                            row["token_usage_in_payload"] = usage(value.get("token_usage", value.get("usage"))) is not None
                            for history in ("input_history", "replacement_history", "output_items"):
                                if isinstance(value.get(history), list):
                                    row[history + "_count"] = len(value[history])
                compactions.append(row)
                continue
            if kind == "inference_started":
                call_id = data.get("inference_call_id")
                if not isinstance(call_id, str) or not call_id or call_id in by_call:
                    issues.append({"code": "missing_or_duplicate_inference_call_id",
                                   "trace": relative(trace, root), "seq": event.get("seq")})
                value, evidence = payload(bundle, data.get("request_payload"), root, issues)
                request = unwrap_request(value)
                definitions = tool_definitions(request)
                observed = catalogue(definitions, catalogues)
                definitions = definition_cache.setdefault(observed, definitions)
                parent = by_response.get(request.get("previous_response_id"))
                previous = request.get("previous_response_id")
                # additional_tools adds/replaces declarations carried by a known
                # previous response. Keep observed and inherited evidence distinct.
                effective = definitions
                if previous and parent is not None:
                    merged = {(tool["namespace"], tool["name"]): tool for tool in parent["_effective"]}
                    merged.update({(tool["namespace"], tool["name"]): tool for tool in definitions})
                    effective = list(merged.values())
                observed_comparison = compare(definitions, expected)
                resolved = not previous or parent is not None or bool(observed_comparison and
                    observed_comparison["complete_expected_catalogue_present"])
                effective_comparison = compare(effective, expected) if resolved else None
                effective_digest = catalogue(effective, catalogues) if resolved else None
                if effective_digest:
                    effective = definition_cache.setdefault(effective_digest, effective)
                row = {"trace": relative(trace, root), "seq": event.get("seq"),
                    "thread_id": data.get("thread_id") or event.get("thread_id"),
                    "turn_id": data.get("codex_turn_id") or event.get("codex_turn_id"),
                    "inference_call_id": data.get("inference_call_id"), "model": data.get("model"),
                    "request_payload": evidence, **input_metrics(request),
                    "transport": "incremental_delta" if previous else "full_request",
                    "previous_response_id": previous,
                    "parent_response_resolved": parent is not None,
                    "observed_catalogue_sha256": observed,
                    "effective_catalogue_sha256": effective_digest,
                    "effective_catalogue_resolved": bool(resolved),
                    "observed_comparison": observed_comparison, "effective_comparison": effective_comparison,
                    "expected_catalogue": relative(expectation, root) if expectation else None,
                    "catalogue_delivery": "complete" if observed_comparison and observed_comparison["complete_expected_catalogue_present"]
                        else "inherited" if previous and not definitions else "partial_update" if previous and definitions
                        else "observed_unverified" if expected is None and definitions else "incomplete",
                    "status": "started", "response_id": None, "usage": None, "usage_sources": [],
                    "usage_conflict": False, "_effective": effective}
                # Export only the classification from metadata; never its values.
                metadata = request.get("client_metadata", {}).get("x-codex-turn-metadata") if isinstance(request.get("client_metadata"), dict) else None
                try:
                    metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
                    request_kind = metadata.get("request_kind") if isinstance(metadata, dict) else None
                except ValueError:
                    request_kind = None
                row["request_kind"] = request_kind if request_kind in ("turn", "prewarm", "compaction", "memory") else None
                requests.append(row)
                by_call[data.get("inference_call_id")] = row
            elif kind in ("inference_completed", "inference_failed", "inference_cancelled"):
                row = by_call.get(data.get("inference_call_id"))
                if row is None:
                    issues.append({"code": "terminal_event_without_request", "trace": relative(trace, root), "seq": event.get("seq")})
                    continue
                row["status"] = kind.removeprefix("inference_")
                response, evidence = payload(bundle, data["response_payload"], root, issues) if "response_payload" in data else (None, None)
                row["response_payload"] = evidence
                response = response if isinstance(response, dict) else {}
                response_id = data.get("response_id") or response.get("response_id")
                row["response_id"] = response_id
                traced_usage = usage(response.get("token_usage"))
                raw = raw_by_id.get((row["thread_id"], response_id))
                if traced_usage is not None:
                    row["usage"], row["usage_sources"] = traced_usage, ["native_trace_response.token_usage"]
                if raw is not None:
                    raw["classification"] = "inference"
                    row["usage_conflict"] = traced_usage is not None and raw["usage"] is not None and traced_usage != raw["usage"]
                    if raw["usage"] is not None:
                        row["usage"] = raw["usage"]
                        row["usage_sources"].append("runner.rawResponse/completed.usage")
                if response_id:
                    by_response[response_id] = row
        for row in by_call.values():
            row.pop("_effective", None)
    # Malformed traces can repeat or omit call IDs. Strip internal source data
    # from every row, including requests no longer referenced by the ID map.
    for row in requests:
        row.pop("_effective", None)
    # Prefer raw completions (including compaction); supplement only genuinely
    # missing responses from exact native trace usage, never snapshot estimates.
    unique = dict(raw_by_id)
    for row in requests:
        key = (row["thread_id"], row["response_id"])
        if row["response_id"] and (key not in unique or unique[key]["usage"] is None):
            unique[key] = {"thread_id": row["thread_id"], "turn_id": row["turn_id"],
                "response_id": row["response_id"], "usage": row["usage"], "classification": "inference"}
    first = {}
    turns = {}
    for index, row in enumerate(requests):
        key = (row["thread_id"], row["turn_id"])
        if row["request_kind"] not in ("compaction", "memory", "prewarm") and key not in first:
            first[key] = index
        row["first_sampling_request_in_turn"] = first.get(key) == index
        turn = turns.setdefault(key, {"thread_id": key[0], "turn_id": key[1], "model_request_count": 0,
            "first_sampling_request_index": None, "first_sampling_input_tokens": None})
        turn["model_request_count"] += 1
        if row["first_sampling_request_in_turn"]:
            turn["first_sampling_request_index"] = index
            turn["first_sampling_input_tokens"] = (row["usage"] or {}).get("input_tokens")
    for row in unique.values():
        key = (row.get("thread_id"), row.get("turn_id"))
        turns.setdefault(key, {"thread_id": key[0], "turn_id": key[1], "model_request_count": 0,
            "first_sampling_request_index": None, "first_sampling_input_tokens": None})
    for key, turn in turns.items():
        completions = [row for row in unique.values() if (row.get("thread_id"), row.get("turn_id")) == key]
        turn.update({"unique_upstream_response_count": len(completions),
            "upstream_responses_with_exact_usage": sum(row["usage"] is not None for row in completions),
            "reported_usage_including_visible_compaction": sum_usage(completions),
            "reported_compaction_usage": sum_usage([row for row in completions if row["classification"] == "compaction"])})
    mismatches = sum(row["effective_comparison"] is not None and row["effective_comparison"]["status"] == "failed"
                     for row in requests)
    unresolved = sum(row["expected_catalogue"] is not None and not row["effective_catalogue_resolved"] for row in requests)
    conflicts = sum(row["usage_conflict"] for row in requests)
    return {"schema_version": 1, "run_directory": str(root),
        "audit_status": "failed" if issues or mismatches or conflicts else "incomplete" if not requests or unresolved else "passed",
        "measurement_policy": {"tokens": "Exact non-null upstream usage only; no estimates or tokenization heuristics",
            "schema_comparison": "Only omitted properties={} on explicit type:object schemas is normalized; constraints and raw hashes are retained",
            "input_chars": "Unicode characters in canonical serialized request.input JSON; not a token estimate",
            "catalogues": "Client-side pre-transport evidence; does not inspect opaque backend transformations",
            "raw_payloads": "Preserved in place; report exports names, counts, hashes and usage only",
            "compaction": "Separate lifecycle evidence; costs included when reported by raw completion usage"},
        "expected_catalogues": [{"path": relative(path, root), "tool_count": len(tools),
            "sha256": fingerprint(tools)} for path, tools in expected_cache.items()],
        "requests": requests, "turns": list(turns.values()), "catalogues": catalogues, "compactions": compactions,
        "raw_response_usage_records": raw_records,
        "totals": {"trace_file_count": len(trace_paths), "model_request_count": len(requests),
            "completed_model_request_count": sum(row["status"] == "completed" for row in requests),
            "requests_with_exact_usage": sum(row["usage"] is not None for row in requests),
            "requests_with_usage_conflict": conflicts,
            "catalogue_mismatch_request_count": mismatches,
            "unresolved_catalogue_request_count": unresolved,
            "compaction_event_count": len(compactions), "unique_upstream_response_count": len(unique),
            "upstream_responses_with_exact_usage": sum(row["usage"] is not None for row in unique.values()),
            "reported_usage_including_visible_compaction": sum_usage(list(unique.values())),
            "reported_compaction_usage": sum_usage([row for row in raw_records if row["classification"] == "compaction"])},
        "issues": issues}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--expected-tools", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.run_directory.is_dir():
        parser.error("run_directory must be an existing directory")
    if args.expected_tools is not None and not args.expected_tools.is_file():
        parser.error("--expected-tools must be an existing JSON catalogue")
    output = args.output.resolve()
    if (output.name in ("events.jsonl", "exposed-tools.json", "dynamic-tools.json") or
            (output.name.startswith("trace") and output.suffix == ".jsonl") or
            "payloads" in output.parts or (args.expected_tools and output == args.expected_tools.resolve())):
        parser.error("--output must be a separate report, outside raw payload files")
    if output.is_file():
        try:
            previous = load_json(output)
            own_report = isinstance(previous, dict) and previous.get("schema_version") == 1 and (
                previous.get("measurement_policy", {}).get("raw_payloads") ==
                "Preserved in place; report exports names, counts, hashes and usage only")
        except (OSError, ValueError, UnicodeError, AttributeError):
            own_report = False
        if not own_report:
            parser.error("--output already exists and is not a trace audit report")
    try:
        report = audit(args.run_directory, args.expected_tools)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, TypeError):
        # JSON/config/payload content may contain credentials. Never include
        # exception text, source fragments or decoded values in an error message.
        print("Trace audit failed: an input could not be read or had an invalid structure.", file=sys.stderr)
        return 2
    print(json.dumps({"output": str(args.output.resolve()), "requests": report["totals"]["model_request_count"],
                      "issues": len(report["issues"])}))
    return 0 if report["audit_status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
