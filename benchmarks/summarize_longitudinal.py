"""Export measured model-token timelines and checkpoint totals, never byte estimates."""
import argparse
import csv
import collections
import hashlib
import json
from pathlib import Path
import sys

KEYS = ("inputTokens", "cachedInputTokens", "cacheWriteInputTokens", "outputTokens",
        "reasoningOutputTokens", "totalTokens")
LABELS = {"direct": "MCP classique", "gateway": "Gateway sans Code Mode", "code": "Gateway avec Code Mode"}


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def usage_sum(records):
    usages = [entry["usage"] for entry in records if isinstance(entry.get("usage"), dict)]
    if not usages:
        return None
    result = {key: sum(value.get(key, 0) for value in usages) for key in KEYS}
    result["uncachedInputTokens"] = result["inputTokens"] - result["cachedInputTokens"]
    return result


def summarize_run(run, campaign):
    seen, completions, turns = set(), [], []
    for turn in run.get("turns", []):
        current = []
        for completion in turn.get("completions", []):
            key = (completion.get("threadId"), completion.get("responseId"))
            if completion.get("duplicate") or key in seen:
                continue
            seen.add(key)
            current.append(completion)
            completions.append(completion)
        measured, cumulative = usage_sum(current), usage_sum(completions)
        if measured is not None and turn.get("measured_usage") is not None:
            assert all(measured[key] == turn["measured_usage"][key] for key in KEYS), (run["mode"], turn["turn"])
            assert measured["uncachedInputTokens"] >= 0
        row = {key: turn.get(key) for key in ("turn", "request_id", "kind", "status", "success", "answer_correct",
               "first_input_tokens", "first_input_source", "usage_status", "model_context_window", "elapsed_ms",
               "errors", "turn_error", "error", "answer", "expected", "native_calls_correct", "mutation_correct")}
        row.update({"model_responses": len(current), "measured_usage": measured,
                    "turn_fingerprint": hashlib.sha256(str(turn.get("turn_id")).encode()).hexdigest(),
                    "measured_cumulative_usage": cumulative,
                    "usage_complete": bool(current) and all(isinstance(item.get("usage"), dict) for item in current),
                    "tool_calls": len(turn.get("tool_calls", [])),
                    "tool_statistics": turn.get("tool_statistics"),
                    "unexpected_requests": len(turn.get("unexpected_requests", [])),
                    "mcp_delta": {key: turn.get("mcp_delta", {}).get(key) for key in
                                  ("requests", "errors", "request_json_bytes", "response_json_bytes", "native_calls_observed")}})
        turns.append(row)
    compactions = []
    folder = campaign / run["mode"]
    tool_names = {tool["name"] for tool in load(folder / "dynamic-tools.json")} if (folder / "dynamic-tools.json").exists() else set()
    actual_function_calls = collections.Counter()
    for trace in (folder / "traces").glob("**/trace.jsonl"):
        for line in trace.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            if event.get("payload", {}).get("type") == "compaction_installed":
                compactions.append({"turn_fingerprint": hashlib.sha256(str(event.get("codex_turn_id")).encode()).hexdigest(),
                                    "unix_ms": event.get("wall_time_unix_ms")})
            if event.get("payload", {}).get("type") == "inference_completed":
                reference = event["payload"].get("response_payload", {}).get("path")
                if reference:
                    payload = (trace.parent / reference).resolve()
                    if not payload.is_relative_to(trace.parent.resolve()):
                        raise ValueError("Trace payload outside its bundle")
                    for item in load(payload).get("output_items", []):
                        if item.get("type") == "function_call":
                            actual_function_calls[item.get("name", "").removeprefix("functions.")] += 1
    checkpoints = {}
    for checkpoint in (0, 1, 2, 3, 10, 20, 40):
        selected = [turn for turn in turns if turn["turn"] <= checkpoint]
        endpoint = next((turn for turn in turns if turn["turn"] == checkpoint), None)
        checkpoints[str(checkpoint)] = {
            "reached": endpoint is not None,
            "business_requests_attempted": sum(turn["turn"] > 0 for turn in selected),
            "business_requests_succeeded": sum(turn["turn"] > 0 and bool(turn["success"]) for turn in selected),
            "first_input_tokens_at_checkpoint": endpoint.get("first_input_tokens") if endpoint else None,
            "measured_cumulative_usage": endpoint.get("measured_cumulative_usage") if endpoint else None,
            "usage_complete_through_checkpoint": endpoint is not None and all(turn["usage_complete"] for turn in selected),
        }
    native_catalogue = {key: value for key, value in (run.get("native_inference_catalogue") or {}).items() if key != "payload"}
    return {"mode": run["mode"], "label": LABELS[run["mode"]], "model": run.get("model"),
            "model_provider": run.get("model_provider"), "status": run.get("status"), "success": run.get("success"),
            "thread_fingerprint": hashlib.sha256(str(run.get("thread_id")).encode()).hexdigest(),
            "catalogue": run.get("catalogue"), "native_inference_catalogue": native_catalogue,
            "actual_model_function_calls": dict(actual_function_calls),
            "unexpected_model_function_calls": {name: count for name, count in actual_function_calls.items() if name not in tool_names},
            "abort_reason": run.get("abort_reason"), "error": run.get("error"),
            "expected_business_turns": run.get("expected_business_turns"),
            "completed_business_turns": run.get("completed_business_turns"),
            "measured_usage": usage_sum(completions), "checkpoints": checkpoints,
            "compaction_count": len(compactions), "compactions": compactions, "turns": turns}


def plot(summary, prefix):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter
    fig, axes = plt.subplots(1, 2, figsize=(13, 5), constrained_layout=True)
    colors = {"direct": "#d97706", "gateway": "#2563eb", "code": "#059669"}
    short_labels = {"direct": "MCP classique", "gateway": "Sans Code Mode", "code": "Avec Code Mode"}
    for run in summary["runs"]:
        points = [turn for turn in run["turns"] if turn.get("first_input_tokens") is not None]
        if points:
            axes[0].plot([turn["turn"] for turn in points], [turn["first_input_tokens"] for turn in points],
                         label=short_labels[run["mode"]], color=colors[run["mode"]], linewidth=2)
            compacted = {event["turn_fingerprint"] for event in run.get("compactions", [])}
            markers = [turn for turn in points if turn["turn_fingerprint"] in compacted]
            if markers:
                axes[0].scatter([turn["turn"] for turn in markers], [turn["first_input_tokens"] for turn in markers],
                                marker="v", s=55, color=colors[run["mode"]], edgecolor="black", linewidth=.5,
                                label="Résumé automatique", zorder=5)
        points = [turn for turn in run["turns"] if turn.get("measured_cumulative_usage") is not None]
        if points:
            axes[1].plot([turn["turn"] for turn in points], [turn["measured_cumulative_usage"]["totalTokens"] for turn in points],
                         label=short_labels[run["mode"]], color=colors[run["mode"]], linewidth=2)
        if not points:
            axes[1].plot([], [], label=run["label"] + " : usage indisponible", color=colors[run["mode"]], linestyle=":")
    axes[0].set_title("Contexte envoyé au début de chaque demande")
    axes[1].set_title("Tokens cumulés : entrée + sortie")
    for axis in axes:
        axis.set_xlabel("Demande (0 = mesure initiale sans appel d’outil)")
        axis.set_ylabel("Tokens réels, cache inclus")
        axis.yaxis.set_major_formatter(FuncFormatter(lambda value, _: "0" if value == 0 else
            f"{value/1000000:g} M" if value >= 1000000 else f"{value/1000:g} k"))
        axis.grid(True, alpha=.2)
        axis.legend(fontsize=8, loc="upper left")
    fig.suptitle("10 000 opérations décrites — même conversation jusqu’à 40 demandes", fontsize=14)
    fig.savefig(str(prefix) + ".png", dpi=170)
    fig.savefig(str(prefix) + ".svg")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign", type=Path)
    parser.add_argument("--json", type=Path, required=True)
    parser.add_argument("--plot-prefix", type=Path)
    parser.add_argument("--plot-deps", type=Path)
    args = parser.parse_args()
    if args.plot_deps:
        sys.path.insert(0, str(args.plot_deps.resolve()))
    manifest = load(args.campaign / "manifest.json")
    results = load(args.campaign / "results.json")
    runs = [summarize_run(run, args.campaign) for run in results]
    summary = {"schema_version": 1, "manifest": manifest,
               "measurement": {"tokens": "non-null rawResponse/completed.usage only; responseId deduplicated",
                               "input": "instructions + API catalogue + conversation history + new tool results",
                               "output": "model-generated text, tool arguments and scripts, final answers",
                               "cumulative": "includes the initial readiness response, all sampling and observed compaction responses",
                               "missing": "null is unmeasured, not zero; no byte-to-token approximation"},
               "runs": sorted(runs, key=lambda run: ("direct", "gateway", "code").index(run["mode"]))}
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    columns = ("mode", "turn", "kind", "success", "first_input_tokens", "inputTokens", "cachedInputTokens",
               "uncachedInputTokens", "outputTokens", "cumulativeInputTokens", "cumulativeOutputTokens", "cumulativeTotalTokens")
    with args.json.with_suffix(".csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for run in summary["runs"]:
            for turn in run["turns"]:
                usage, cumulative = turn.get("measured_usage") or {}, turn.get("measured_cumulative_usage") or {}
                row = {key: turn.get(key) for key in ("turn", "kind", "success", "first_input_tokens")}
                row.update({"mode": run["mode"], **{key: usage.get(key) for key in KEYS if key in columns},
                            "uncachedInputTokens": usage.get("uncachedInputTokens"),
                            "cumulativeInputTokens": cumulative.get("inputTokens"),
                            "cumulativeOutputTokens": cumulative.get("outputTokens"),
                            "cumulativeTotalTokens": cumulative.get("totalTokens")})
                writer.writerow(row)
    if args.plot_prefix:
        args.plot_prefix.parent.mkdir(parents=True, exist_ok=True)
        plot(summary, args.plot_prefix)
    for run in summary["runs"]:
        print(json.dumps({"mode": run["mode"], "success": run["success"], "initial": run["checkpoints"]["0"],
                          "after3": run["checkpoints"]["3"], "after40": run["checkpoints"]["40"],
                          "abort": run["abort_reason"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
