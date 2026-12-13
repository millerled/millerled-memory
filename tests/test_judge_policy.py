"""Judge governance with synthetic hook records, a fixed clock and no model network."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from threading import Barrier

import pytest

from core.config import MemoryConfig
from core.judge import JUDGE_DELTA, MemoryJudge, hook_judge_actions, record_injection_trace
from core.maintainer import Maintainer
from core.quality import report
from core.retrieval import Retriever
from core.store import MemoryStore, db_session
from core.write_gate import WriteGate
from memory_mcp_v2 import create_server_v2
from memory_hook_v2 import _build_dynamic_context


@pytest.fixture
def lab(tmp_path, monkeypatch):
    class Clock(datetime):
        instant = datetime(2026, 3, 1, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

    monkeypatch.setattr("core.judge.datetime", Clock)
    monkeypatch.setattr("memory_mcp_v2.datetime", Clock)
    path = tmp_path / "config.yaml"

    def setup(shadow=False):
        path.write_text(json.dumps({
            "storage": {"data_dir": str(tmp_path / "data"), "export_dir": str(tmp_path / "views")},
            "judge": {"enabled": True, "shadow_mode": shadow, "min_exposures": 3, "bad_ratio": 0.8},
            "hook": {"min_score": 0.6, "max_age_days": 0},
        }), encoding="utf-8")
        # Do not use any per-user config, source data or models.
        return MemoryStore(replace(MemoryConfig.load(path), obsidian_vault=None))

    return Clock, path, setup


def seed(store, label="remember-lookup", *, promote=True):
    pid = WriteGate(store).propose(kind="rule", content=label, project="P", source_agent="fixture",
                                   session_id="seed")["id"]
    if not promote:
        return pid
    Maintainer(store).run()
    with closing(store.connect_main_ro()) as db:
        return db.execute("SELECT record_id FROM promotions WHERE proposal_id=?", (pid,)).fetchone()[0]


def expose(store, rid, session, verdict, *, prompt=None, score=0.7, client="claude"):
    return record_injection_trace(store, client=client, session_id=session, prompt=prompt or verdict,
        items=[dict(id=rid, content="fixture evidence", project="P", kind="rule", score=score)])


def fake(trace):
    verdict = trace["prompt"].split()[0]
    return [dict(record_id=it["id"], verdict=verdict, confidence=0.95) for it in trace["items"]]


def call(server, name, **args):
    result = asyncio.run(server.call_tool(name, args))
    assert not result.is_error
    return result.structured_content


@pytest.mark.parametrize("raw", [None, True, "false", 0, ["false"]])
def test_default_or_malformed_shadow_cannot_apply(lab, raw):
    _, _, setup = lab
    assert setup(raw).cfg.judge_shadow_mode
    assert not setup(raw).cfg.judge_can_act


def test_shadow_isolates_old_rows_and_preserves_genuine_wrong(lab):
    clock, _, setup = lab
    store = setup(True)
    a, b = seed(store), seed(store, "manual-wrong")
    inst = clock.instant.isoformat()
    with db_session(store.connect_usage) as db:
        db.execute("INSERT INTO hook_suppress VALUES (?,?,?,?)", (a, 99, "old", inst))
    store.record_usage([
        (inst, "judge_old1", "cloud-judge", a, "negative_signal", 0, 1.),
        (inst, "judge_old2", "cloud-judge", a, "negative_signal", 0, 1.),
        (inst, "judge_old3", "cloud-judge", a, "judge_helpful", 0, 1.),
        (inst, '["cloud-judge","one"]', "cloud-judge", b, "negative_signal", 0, 1.),
        (inst, '["cloud-judge","two"]', "cloud-judge", b, "negative_signal", 0, 1.),
    ])
    for i in range(4):
        expose(store, a, f"judge-{i}", "MISLEADING")
    expose(store, a, "helpful", "HELPFUL")
    judge = MemoryJudge(store, judge_fn=fake)
    ran = judge.evaluate_pending()
    assert ran["would_penalize"] == [a] and not ran["newly_penalized"]
    assert not hook_judge_actions(store)
    assert judge.build_report()["legacy_suppressions_ignored"] == 1
    assert Maintainer(store).run().negative_flagged_ids == [b]
    with closing(store.connect_main_ro()) as db:
        assert tuple(db.execute("SELECT tier,last_confirmed_at FROM records WHERE id=?", (a,)).fetchone()) == ("hot", None)
    with closing(store.connect_usage()) as db:
        assert db.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 5
        assert db.execute("SELECT count(*) FROM judge_evaluations").fetchone()[0] == 5
        assert db.execute("SELECT count(*) FROM judge_policy_controls").fetchone()[0] == 0
    stats = next(iter(report(store.cfg).values()))
    assert stats["signals"] == {"negative_signal": 2}
    assert stats["legacy_judge_signals"] == {"judge_helpful": 1, "negative_signal": 2}


def test_gate_needs_distinct_current_decisive_exposures_in_active_mode(lab):
    clock, _, setup = lab
    store = setup()
    rid = seed(store)
    judge = MemoryJudge(store, judge_fn=fake)
    shadow_store = MemoryStore(replace(store.cfg, judge_shadow_mode=True))
    for i in range(3):
        expose(shadow_store, rid, f"shadow-{i}", "NOISE")
    for i in range(5):
        expose(store, rid, "duplicate-session", "NOISE", prompt=f"NOISE {i}")
    for session in ("default", "claude", ""):
        expose(store, rid, session, "NOISE")
    current = clock.instant
    clock.instant -= timedelta(days=31)
    for i in range(3):
        expose(store, rid, f"old-{i}", "NOISE")
    clock.instant = current
    assert not judge.evaluate_pending()["newly_suppressed"]
    for i in range(2):
        expose(store, rid, f"adverse-{i}", "NOISE")
    expose(store, rid, "helpful", "HELPFUL")
    assert not judge.evaluate_pending()["newly_suppressed"]  # 3/4 not enough.
    expose(store, rid, "unknown-one", "UNCERTAIN")
    expose(store, rid, "unknown-two", "UNCERTAIN")
    expose(store, rid, "adverse-final", "NOISE")
    assert not judge.evaluate_pending()["newly_suppressed"]  # 4/5 adverse but only 5/7 evaluable.
    for i in range(3):
        expose(store, rid, f"fresh-{i}", "NOISE")
    assert judge.evaluate_pending()["newly_suppressed"] == [rid]
    assert hook_judge_actions(store) == {rid: "suppress"}
    assert not hook_judge_actions(shadow_store)


def test_ttl_ack_retry_and_promotion_alias(lab):
    clock, path, setup = lab
    store = setup()
    pid = seed(store, promote=False)
    admin = create_server_v2(path, default_agent="fixture")

    def used(session, rid=pid):
        return call(admin, "ack_memory", outcome="used", session_id=session, record_ids=[rid])

    assert used("before-promotion")["newly_recorded"] == 1
    Maintainer(store).run()
    with closing(store.connect_main_ro()) as db:
        rid = db.execute("SELECT record_id FROM promotions WHERE proposal_id=?", (pid,)).fetchone()[0]
    judge = MemoryJudge(store, judge_fn=fake)

    def group(name, target=rid):
        for i in range(3):
            expose(store, target, f"{name}-{i}", "NOISE")
        return judge.evaluate_pending()

    assert not group("provisional", pid)["newly_suppressed"]
    assert group("first")["newly_suppressed"] == [rid]
    assert Retriever(store)._recall_single("remember-lookup", project="P")[0]["id"] == rid
    assert "remember-lookup" not in _build_dynamic_context(store, "remember-lookup", client="claude", session_id="view-denied")
    assert used("default", rid)["newly_recorded"] == 1
    assert hook_judge_actions(store) == {rid: "suppress"}
    assert used("before-promotion")["deduplicated"] == 1
    assert hook_judge_actions(store) == {rid: "suppress"}
    assert used("new-use")["newly_recorded"] == 1
    assert not hook_judge_actions(store)
    assert "remember-lookup" in _build_dynamic_context(store, "remember-lookup", client="claude", session_id="view-released")
    assert not group("delay")["newly_suppressed"]  # Exact acknowledgement instant is not new evidence.
    clock.instant += timedelta(seconds=1)
    assert group("after-use")["newly_suppressed"] == [rid]
    assert used("new-use", rid)["deduplicated"] == 1
    assert hook_judge_actions(store) == {rid: "suppress"}
    clock.instant += timedelta(days=29)
    assert hook_judge_actions(store) == {rid: "suppress"}
    for i in range(3):
        expose(store, rid, f"before-expiry-{i}", "NOISE")
    clock.instant += timedelta(days=1)
    assert not hook_judge_actions(store)
    assert not judge.evaluate_pending()["newly_suppressed"]  # Delayed verdicts won't restart TTL.
    clock.instant += timedelta(seconds=1)
    assert group("after-expiry")["newly_suppressed"] == [rid]


def test_minus_half_is_hook_reorder_not_rejection_or_core_decay(lab, monkeypatch):
    _, _, setup = lab
    store = setup()
    rid, second = seed(store), seed(store, "second-item")
    for i in range(3):
        expose(store, rid, f"misleading-{i}", "MISLEADING")
    assert MemoryJudge(store, judge_fn=fake).evaluate_pending()["newly_penalized"] == [rid]
    assert JUDGE_DELTA == -0.5
    assert not Maintainer(store).run().negative_flagged_ids
    monkeypatch.setattr(Retriever, "_recall_single", lambda *args, **kwargs: [
        dict(id=rid, score=0.95, freshness_score=1, kind="rule", project="P", content="item-one"),
        dict(id=second, score=0.65, freshness_score=1, kind="rule", project="P", content="item-two"),
    ])
    active = _build_dynamic_context(store, "configuration", client="claude", session_id="new")
    shadow = _build_dynamic_context(MemoryStore(replace(store.cfg, judge_shadow_mode=True)),
                                    "configuration", client="claude", session_id="shadow")
    assert active.index("item-two") < active.index("item-one")
    assert shadow.index("item-one") < shadow.index("item-two")
    with closing(store.connect_main_ro()) as db:
        assert tuple(db.execute("SELECT tier,freshness_score,last_confirmed_at FROM records WHERE id=?",
                                (rid,)).fetchone()) == ("hot", 1., None)


def test_dry_run_and_concurrent_judge_retries_do_not_double_vote(lab):
    _, _, setup = lab
    store = setup()
    rid = seed(store)
    for i in range(3):
        expose(store, rid, f"session-{i}", "NOISE")
    dry = MemoryJudge(store, judge_fn=fake)
    assert dry.evaluate_pending(dry_run=True)["evaluated_items"] == 3
    assert dry.build_report()["helpful_rate"] is None
    assert not hook_judge_actions(store)

    gate = Barrier(2, timeout=8)
    def score(trace):
        if trace["session_id"] == "session-0":
            gate.wait()
        return fake(trace)

    def run(_):
        return MemoryJudge(store, judge_fn=score).evaluate_pending()

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(run, range(2)))
    assert sum(r["evaluated_items"] for r in results) == 3
    assert sum(len(r["newly_suppressed"]) for r in results) == 1


def test_restore_does_not_reapply_older_hook_controls(lab, tmp_path):
    from core.recovery import restore
    from sync_vps_memory import daily_snapshot

    clock, _, setup = lab
    store = setup()
    rid = seed(store)
    for i in range(3):
        expose(store, rid, f"session-{i}", "NOISE")
    judge = MemoryJudge(store, judge_fn=fake)
    assert judge.evaluate_pending()["newly_suppressed"] == [rid]
    saved = daily_snapshot(store.cfg, clock.instant)
    dest = tmp_path / "recovered"
    assert restore(saved, dest)["judge_policies_reset"] == 1
    restored = MemoryStore(replace(store.cfg, usage_db=dest / "data/usage.sqlite"), readonly=True)
    assert not hook_judge_actions(restored)
    assert MemoryJudge(restored, judge_fn=fake).build_report()["total_evaluated"] == 3
    assert hook_judge_actions(store) == {rid: "suppress"}


def test_old_store_without_policy_tables_fails_open_and_keeps_audit(lab):
    _, _, setup = lab
    store = setup()
    with db_session(store.connect_usage) as db:
        db.execute("INSERT INTO hook_suppress VALUES ('old-rec',12,'legacy','2026-01-01')")
        db.execute("DROP TABLE judge_policy_controls")
        db.execute("DROP TABLE judge_policy_samples")
    assert not hook_judge_actions(MemoryStore(store.cfg, readonly=True))
    upgraded = MemoryStore(store.cfg)
    assert MemoryJudge(upgraded).build_report()["legacy_suppressions_ignored"] == 1
    assert not hook_judge_actions(upgraded)


def test_old_already_applied_tier_and_confirmation_are_not_guessed(lab):
    clock, _, setup = lab
    store = setup(True)
    a, b = seed(store), seed(store, "legacy-anchor")
    historic = clock.instant.isoformat()
    with db_session(store.connect_main_rw) as db:
        db.execute("UPDATE records SET tier='cold',freshness_score=.10 WHERE id=?", (a,))
        db.execute("UPDATE records SET last_confirmed_at=? WHERE id=?", (historic, b))
    store.record_usage([
        (historic, "judge_1", "cloud-judge", a, "negative_signal", 0, 1.),
        (historic, "judge_2", "cloud-judge", a, "negative_signal", 0, 1.),
        (historic, "judge_3", "cloud-judge", b, "judge_helpful", 0, 1.),
    ])
    assert not Maintainer(store).run().negative_flagged_ids
    with closing(store.connect_main_ro()) as db:
        assert db.execute("SELECT tier FROM records WHERE id=?", (a,)).fetchone()[0] == "cold"
        assert db.execute("SELECT last_confirmed_at FROM records WHERE id=?", (b,)).fetchone()[0] == historic


def test_unseal_uses_authenticated_identity_not_self_reported_actor(lab, tmp_path):
    from starlette.testclient import TestClient
    from memory_mcp_v2 import build_http_app

    _, path, setup = lab
    store = setup()
    rid = seed(store)
    for i in range(3):
        expose(store, rid, f"session-{i}", "NOISE")
    assert MemoryJudge(store, judge_fn=fake).evaluate_pending()["newly_suppressed"] == [rid]
    tokens = tmp_path / "tokens.yaml"
    tokens.write_text("one: owner-fixture\ntwo: unknown-agent\n", encoding="utf-8")
    with TestClient(build_http_app(path, tokens_file=tokens), base_url="http://127.0.0.1:8390") as client:
        def used(token):
            response = client.post("/mcp", headers={"Authorization": f"Bearer {token}",
                "Accept": "application/json,text/event-stream", "MCP-Protocol-Version": "2025-06-18"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ack_memory",
                      "arguments": {"record_ids": [rid], "outcome": "used",
                                    "agent_id": "owner-fixture", "session_id": "attempt"}}})
            assert response.status_code == 200
            return response.json()["result"]["structuredContent"]

        assert used("two")["newly_recorded"] == 1
        assert hook_judge_actions(store) == {rid: "suppress"}
        assert used("one")["newly_recorded"] == 1
        assert not hook_judge_actions(store)
