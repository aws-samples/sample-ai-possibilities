from lerobot_dq.evaluate import boundary_error, evaluate, evaluation_report


def record(episode_id, status="pass", start=1.0, end=8.0, outcome="success", flags=(), duration=10.0):
    assessed = status in ("pass", "review")
    return {
        "episode_id": episode_id,
        "status": status,
        "outcome": outcome if assessed else None,
        "flags": list(flags),
        "usable_start_s": start if assessed else None,
        "usable_end_s": end if assessed else None,
        "cameras": [{"duration_s": duration}],
    }


def test_boundary_error_against_a_human_reference():
    result = evaluate(
        [record("e1", start=1.5, end=7.0)], [{"episode_id": "e1", "usable_start_s": 1.0, "usable_end_s": 8.0}]
    )
    assert (result["rows"][0]["start_error_s"], result["rows"][0]["end_error_s"]) == (0.5, -1.0)
    assert result["boundaries"] == {
        "compared": 2,
        "mean_abs_error_s": 0.75,
        "max_abs_error_s": 1.0,
        "within_tolerance": 2,
    }


def test_padded_clip_is_compared_with_its_unpadded_control():
    records = [record("e1", start=1.0, end=8.0), record("e1-padded", start=4.5, end=11.0, duration=17.0)]
    reference = [{"episode_id": "e1-padded", "control_episode_id": "e1", "pad_head_s": 3.0, "pad_tail_s": 4.0}]
    row = evaluate(records, reference)["rows"][0]
    assert row["padding_excluded"] is True
    assert (row["start_error_s"], row["end_error_s"]) == (0.5, 0.0)
    assert row["missed"] == []


def test_padding_left_in_the_usable_window_is_a_missed_issue():
    records = [record("e1-padded", start=0.5, end=16.5, duration=17.0)]
    reference = [{"episode_id": "e1-padded", "pad_head_s": 3.0, "pad_tail_s": 4.0}]
    result = evaluate(records, reference)
    assert result["rows"][0]["padding_excluded"] is False
    assert result["rows"][0]["missed"] == ["idle_padding"]
    assert result["padding"] == {"clips": 1, "excluded": 0}


def test_missed_status_outcome_and_flags_are_listed():
    records = [
        record("truncated", status="pass"),
        record("failed", outcome="success"),
        record("blurry", status="review"),
    ]
    reference = [
        {"episode_id": "truncated", "expected_status": "not_assessable"},
        {"episode_id": "failed", "outcome": "failure"},
        {"episode_id": "blurry", "flags": ["blur"]},
        {"episode_id": "never-audited", "expected_status": "pass"},
    ]
    result = evaluate(records, reference)
    assert [row["missed"] for row in result["rows"]] == [
        ["status:not_assessable"],
        ["outcome:failure"],
        ["flag:blur"],
        ["episode_absent"],
    ]
    assert result["missed_issues"] == 4


def test_abstentions_and_processing_errors_are_counted_separately():
    records = [
        record("unsure", status="review", outcome="unclear"),
        record("no-window", status="review", start=None, end=None),
        record("broken", status="processing_error"),
        record("unreadable", status="not_assessable"),
    ]
    result = evaluate(records, [{"episode_id": r["episode_id"]} for r in records])
    assert (result["abstentions"], result["processing_errors"], result["missed_issues"]) == (2, 1, 0)
    assert "Abstentions: 2" in evaluation_report(result)


def test_join_between_two_episodes():
    found = boundary_error([{"start_sec": 0.0, "end_sec": 6.5}, {"start_sec": 7.0, "end_sec": 15.0}], 6.77)
    assert (found["detected_boundary_s"], found["error_s"]) == (7.0, 0.23)
    assert boundary_error([{"start_sec": 0.0, "end_sec": 15.0}], 6.77)["error_s"] is None
