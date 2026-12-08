"""Compare audit results with a reference: boundary error, missed issues, abstentions.

A reference line names an episode and any of:
  usable_start_s, usable_end_s   boundaries from a person or from known offsets
  pad_head_s, pad_tail_s         idle padding known to be in the clip
  control_episode_id             the same episode without padding, audited in the same run
  expected_status, outcome, flags
"""

from __future__ import annotations

from statistics import mean

DEFAULT_TOLERANCE_S = 1.0


def evaluate(records: list[dict], reference: list[dict], tolerance_s: float = DEFAULT_TOLERANCE_S) -> dict:
    by_id = {r["episode_id"]: r for r in records}
    rows = [_compare(ref, by_id, tolerance_s) for ref in reference]

    errors = [abs(e) for row in rows for e in (row.get("start_error_s"), row.get("end_error_s")) if e is not None]
    padded = [row for row in rows if "padding_excluded" in row]
    return {
        "episodes": len(rows),
        "tolerance_s": tolerance_s,
        "boundaries": {
            "compared": len(errors),
            "mean_abs_error_s": round(mean(errors), 2) if errors else None,
            "max_abs_error_s": round(max(errors), 2) if errors else None,
            "within_tolerance": sum(e <= tolerance_s for e in errors),
        },
        "padding": {"clips": len(padded), "excluded": sum(row["padding_excluded"] for row in padded)},
        "missed_issues": sum(len(row["missed"]) for row in rows),
        "abstentions": sum(row["abstained"] for row in rows),
        "processing_errors": sum(row["status"] == "processing_error" for row in rows),
        "rows": rows,
    }


def evaluation_report(result: dict) -> str:
    boundaries, padding = result["boundaries"], result["padding"]
    lines = [
        "# Evaluation against reference",
        "",
        f"- Episodes compared: {result['episodes']}",
        f"- Boundaries compared: {boundaries['compared']} "
        f"(mean abs error {_fmt(boundaries['mean_abs_error_s'])} s, max {_fmt(boundaries['max_abs_error_s'])} s, "
        f"{boundaries['within_tolerance']} within {result['tolerance_s']} s)",
        f"- Known idle padding excluded: {padding['excluded']} of {padding['clips']} clips",
        f"- Missed issues: {result['missed_issues']}",
        f"- Abstentions: {result['abstentions']}",
        f"- Processing errors: {result['processing_errors']}",
        "",
        "| Episode | Status | Usable window (s) | Start error (s) | End error (s) | Padding excluded | Missed |",
        "|---|---|---|---:|---:|---|---|",
    ]
    for row in result["rows"]:
        window = "-" if row["usable_start_s"] is None else f"{row['usable_start_s']:.1f} - {row['usable_end_s']:.1f}"
        excluded = {True: "yes", False: "no", None: "-"}[row.get("padding_excluded")]
        lines.append(
            f"| `{row['episode_id']}` | {row['status']} | {window} | {_fmt(row.get('start_error_s'))} | "
            f"{_fmt(row.get('end_error_s'))} | {excluded} | {', '.join(row['missed']) or '-'} |"
        )
    return "\n".join(lines) + "\n"


def _compare(ref: dict, by_id: dict[str, dict], tolerance_s: float) -> dict:
    record = by_id.get(ref["episode_id"])
    row = {
        "episode_id": ref["episode_id"],
        "status": "absent",
        "usable_start_s": None,
        "usable_end_s": None,
        "missed": [],
        "abstained": False,
    }
    if record is None:
        row["missed"].append("episode_absent")
        return row

    start, end = record["usable_start_s"], record["usable_end_s"]
    assessed = record["status"] in ("pass", "review")
    row.update(status=record["status"], usable_start_s=start, usable_end_s=end)
    row["abstained"] = assessed and (start is None or record["outcome"] == "unclear")

    if ref.get("expected_status") and record["status"] != ref["expected_status"]:
        row["missed"].append(f"status:{ref['expected_status']}")
    if assessed and ref.get("outcome") and record["outcome"] != ref["outcome"]:
        row["missed"].append(f"outcome:{ref['outcome']}")
    row["missed"] += [f"flag:{flag}" for flag in ref.get("flags", []) if assessed and flag not in record["flags"]]

    if start is None:
        return row
    if "usable_start_s" in ref:
        row["start_error_s"] = round(start - ref["usable_start_s"], 2)
        row["end_error_s"] = round(end - ref["usable_end_s"], 2)
    if "pad_head_s" in ref:
        head = ref["pad_head_s"]
        duration = max(c.get("duration_s", 0.0) for c in record["cameras"])
        excluded = start >= head - tolerance_s and end <= duration - ref["pad_tail_s"] + tolerance_s
        row["padding_excluded"] = excluded
        if not excluded:
            row["missed"].append("idle_padding")
        control = by_id.get(ref.get("control_episode_id"))
        if control and control["usable_start_s"] is not None:
            # With the padding removed, the window should match the unpadded control.
            row["start_error_s"] = round(start - head - control["usable_start_s"], 2)
            row["end_error_s"] = round(end - head - control["usable_end_s"], 2)
    return row


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


ATTEMPTS = [
    {
        "id": "attempts",
        "description": "Each separate attempt at the task, from when the robot starts moving until it is back at rest",
        "fields": [{"name": "summary", "type": "string", "description": "What the robot does in this attempt"}],
    }
]


def boundary_error(segments: list[dict], expected_s: float) -> dict:
    """How close the nearest segment start is to a known join between two episodes."""
    starts = sorted(s["start_sec"] for s in segments)
    later = [s for s in starts if s > 0.5]
    nearest = min(later, key=lambda s: abs(s - expected_s)) if later else None
    return {
        "expected_boundary_s": round(expected_s, 2),
        "segments": [(round(s["start_sec"], 2), round(s["end_sec"], 2)) for s in segments],
        "detected_boundary_s": nearest,
        "error_s": None if nearest is None else round(nearest - expected_s, 2),
    }
