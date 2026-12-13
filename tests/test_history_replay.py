import json

import pytest

from eval.replay_v2_history import read_jsonl, replay


def test_labeled_replay_uses_prior_other_session_evidence(tmp_path):
    def rows(name, lines):
        path = tmp_path / name
        path.write_text("\n".join(json.dumps(row) for row in lines), encoding="utf-8")
        return list(read_jsonl(path))

    original = "2026-01-01T00:00:00+00:00"
    changed = "2026-02-01T00:00:00+00:00"
    later = "2026-03-01T00:00:00+00:00"
    timeline = rows("events.jsonl", [
        dict(at=ts, project="A", session="writer", id=str(i), kind="workflow", slot="backup",
             content=f"夜间备份保留 {days} 天")
        for i, (ts, days) in enumerate(((original, 7), (changed, 14)))
    ])
    query = dict(query="备份保留多久", project="A", session="reader", group="revision")
    cases = rows("cases.jsonl", [
        dict(query, at=original, expected=[]),
        dict(query, at=changed, expected=["0"]),  # Equal-timestamp event is not visible.
        dict(query, at=later, expected=["1"], obsolete=["0"]),
        dict(query, at=later, project="B", expected=[], group="wrong_scope"),
    ])
    totals = replay(timeline, cases, tmp_path, 8)["totals"]
    assert (totals["positives"], totals["available"], totals["top1"], totals["topk"]) == (2, 2, 2, 2)
    assert (totals["negatives"], totals["false_hits"], totals["obsolete_topk"], totals["foreign"]) == (2, 0, 0, 0)
    with pytest.raises(ValueError, match="case row"):
        replay(timeline, [dict(cases[1], expected=["1"])], tmp_path, 8)
    with pytest.raises(ValueError, match="case row"):
        replay(timeline, [dict(cases[1], session="writer")], tmp_path, 8)

    # Both independently labeled sources must still match after same-time dedup.
    duplicate = dict(timeline[0], id="copy", session="another-writer")
    copies = [cases[1], dict(cases[1], session="another-reader", expected=["copy"])]
    result = replay([*timeline, duplicate], copies, tmp_path, 8)
    assert result["promoted_events"] == 2
    assert result["totals"]["top1"] == result["totals"]["available"] == 2
