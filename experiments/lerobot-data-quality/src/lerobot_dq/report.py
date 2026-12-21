"""Markdown reports for people. The JSON and JSONL files next to them are the data."""

from __future__ import annotations

MAX_ROWS = 200

_STATUS_HELP = {
    "pass": "assessed, task visibly succeeded, nothing flagged",
    "review": "assessed, but a person should look (see reasons)",
    "not_assessable": "input problem: missing, corrupt, undecodable or truncated",
    "processing_error": "model or service error; no verdict yet",
}


def batch_report(summary: dict, records: list[dict]) -> str:
    lines = [
        f"# Batch `{summary['batch']}`",
        "",
        f"Project `{summary['project']}` · collection `{summary['collection']}` · "
        f"{summary['episodes']} episodes · {summary['items']} recordings · completed {summary['completed_at']}",
    ]
    if summary.get("retry_of"):
        lines.append(f"\nRetry of batch `{summary['retry_of']}`.")
    model = summary.get("model")
    if model:
        name = model.get("inference_profile") or model["analyzer"]
        usage = summary["usage"]
        lines.append(
            f"\nAnalyzer `{name}` (prompt v{model['prompt_version']}) · {usage['calls']} model calls · "
            f"{usage['input_tokens']:,} input / {usage['output_tokens']:,} output tokens"
        )
        if model["analyzer"] == "mock":
            lines.append("\n> Mock analyzer: outcomes and boundaries below are not model judgements.")

    lines += ["", "## Status", "", "| Status | Episodes | Meaning |", "|---|---:|---|"]
    lines += [f"| `{status}` | {count} | {_STATUS_HELP[status]} |" for status, count in summary["counts"].items()]

    if summary["reasons"]:
        lines += ["", "## Reasons", "", "| Reason | Episodes |", "|---|---:|"]
        lines += [f"| `{reason}` | {count} |" for reason, count in summary["reasons"].items()]

    if summary["reports"]["retry_manifest"]:
        lines += [
            "",
            "## Retry",
            "",
            f"{summary['counts']['processing_error']} episode(s) hit a model or service error. "
            f"Upload `{summary['reports']['retry_manifest']}` as a new manifest to audit only those; "
            "results already stored are reused.",
        ]

    lines += [
        "",
        "## Episodes",
        "",
        "| Episode | Status | Outcome | Usable window (s) | Flags | Reasons |",
        "|---|---|---|---|---|---|",
    ]
    for record in records:
        window = "-"
        if record["usable_start_s"] is not None:
            window = f"{record['usable_start_s']:.1f} - {record['usable_end_s']:.1f}"
        lines.append(
            f"| `{record['episode_id']}` | {record['status']} | {record['outcome'] or '-'} | {window} | "
            f"{', '.join(record['flags']) or '-'} | {', '.join(record['reasons']) or '-'} |"
        )
    if summary["episodes"] > len(records):
        lines.append(f"\nShowing {len(records)} of {summary['episodes']} episodes. `episodes.jsonl` has all of them.")
    return "\n".join(lines) + "\n"


def collection_report(rollup: dict) -> str:
    totals = rollup["totals"]
    lines = [
        f"# Collection `{rollup['collection']}`",
        "",
        f"Project `{rollup['project']}` · updated {rollup['updated_at']}",
        "",
        f"**{totals['episodes']} episodes audited** across finished batches: "
        f"{totals['pass']} pass · {totals['review']} review · {totals['not_assessable']} not assessable · "
        f"{totals['processing_error']} processing errors.",
    ]
    if rollup["pending_batches"]:
        lines.append(f"\nStill running: {', '.join(f'`{b}`' for b in rollup['pending_batches'])}.")
    if rollup["failed_batches"]:
        lines.append(f"\nFailed: {', '.join(f'`{b}`' for b in rollup['failed_batches'])}.")

    lines += [
        "",
        "| Batch | Status | Registered | Episodes | Pass | Review | Not assessable | Processing errors |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for batch in rollup["batches"]:
        counts = batch["counts"] or {}
        name = f"`{batch['batch']}`" + (f" (retry of `{batch['retry_of']}`)" if batch["retry_of"] else "")
        cells = [str(counts.get(s, "-")) for s in ("pass", "review", "not_assessable", "processing_error")]
        lines.append(
            f"| {name} | {batch['status']} | {batch['registered_at']} | {batch['episodes']} | {' | '.join(cells)} |"
        )
    return "\n".join(lines) + "\n"
