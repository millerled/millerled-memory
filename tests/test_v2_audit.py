"""Regression coverage for the December v2 audit. All writes use temporary stores."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
import json
import shutil
import sqlite3

import pytest

from adapters import codex
from core.compiler import ViewCompiler
from core.config import MemoryConfig
from core.embeddings import LocalEmbedder
from core.maintainer import Maintainer
from core.quality import report
from core.retrieval import Retriever
from core.sources import verify_local
from core.store import MemoryStore, db_session
from core.tombstone import TombstoneLedger
from core.write_gate import WriteGate
from memory_mcp_v2 import create_server_v2
from sync_vps_memory import daily_snapshot, open_local_queue_store, pull_from_vps


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "memory.yaml"
    path.write_text(f"storage:\n  data_dir: '{(tmp_path/'data').as_posix()}'\n"
                    f"  export_dir: '{(tmp_path/'views').as_posix()}'\n"
                    f"  obsidian_vault: '{(tmp_path/'vault').as_posix()}'\n", encoding="utf-8")
    return path


@pytest.fixture
def store(config):
    return MemoryStore(MemoryConfig.load(config))


def add(store, text="alphatest", project="A", **kwargs):
    return WriteGate(store).propose(kind="rule", project=project, entity="shared",
                                    content=text, source_agent="tester", session_id="s", **kwargs)["id"]


def test_project_hop(store):
    add(store)
    add(store, "betatest", "B")
    Maintainer(store).run()
    hits = Retriever(store).recall("alphatest", project="A", agent_id="a", session_id="s")
    assert [r["project"] for r in hits] == ["A"]


def test_forget_invalidates_live_cache(store):
    emb = LocalEmbedder(enabled=True, embed_fn=lambda texts: [[1., 0.] for _ in texts])
    add(store)
    Maintainer(store, emb).run()
    r = Retriever(store, emb)
    def lookup():
        return r.recall("zzzz", agent_id="a", session_id="s")
    rid = lookup()[0]["id"]
    if r._vec_cache_np is not None:
        assert all(vec is None for _, vec in r._vec_cache_rows)
    assert TombstoneLedger(store).forget_record(rid)["ok"]
    assert not lookup()


def test_tombstone_clears_all_pending_scopes(store):
    for project in ["", "A", "B"]:
        add(store, project=project)
    TombstoneLedger(store).add_pattern(kind="rule", entity="shared", content="alphatest")
    assert not Retriever(store)._recall_single("alphatest")


def test_interrupt_partial_rotation_project(store, tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    root.mkdir()
    path = root / "log.jsonl"
    turn = json.dumps(dict(role="user", text="请记住每次发版前必须先跑 ruff check。", cwd=r"D:\src\atlas"))
    path.write_text(turn+"\n"+turn[:15], encoding="utf-8")
    original = codex.ingest_turns
    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("interrupted")
    monkeypatch.setattr(codex, "ingest_turns", interrupt)
    with pytest.raises(RuntimeError):
        codex.collect_codex(store, root=root)
    monkeypatch.setattr(codex, "ingest_turns", original)
    assert codex.collect_codex(store, root=root)["accepted"] == 1
    with store.connect_staging() as conn:
        assert tuple(conn.execute("SELECT project,mention_count FROM proposals").fetchone()) == ("atlas", 1)
    with path.open("a", encoding="utf-8") as out:
        out.write(turn[15:]+"\n")
    assert codex.collect_codex(store, root=root)["turns_seen"] == 1
    assert codex.collect_codex(store, root=root)["turns_seen"] == 0
    path.write_text(turn+"\n", encoding="utf-8")
    assert codex.collect_codex(store, root=root)["turns_seen"] == 1


def test_expired_never_promoted(store):
    add(store)
    with store.connect_staging() as conn:
        conn.execute("UPDATE proposals SET expires_at='2000-01-01'")
    assert not Retriever(store)._recall_single("alphatest")
    assert Maintainer(store).run().promoted_count == 0
    with store.connect_staging() as conn:
        assert conn.execute("SELECT route_tier FROM proposals").fetchone()[0] == "T3_REVIEW"


def test_batch_slot_conflict(store):
    add(store, slot_key="proj.one")
    add(store, "betatest", slot_key="proj.one")
    result = Maintainer(store).run()
    assert (result.promoted_count, result.parked_conflict_count) == (1, 1)


@pytest.mark.parametrize("mode", ["literal", "lexical"])
def test_source_modes(store, mode):
    add(store)
    Maintainer(store).run()
    result = Retriever(store).search_sources("alphatest", search_mode=mode)
    assert result["count"] == 1
    assert result["matches"][0]["source_verified"] is None


def test_local_verification_boundary(store, tmp_path):
    vault = store.cfg.obsidian_vault
    vault.mkdir()
    rows = []
    for p in (vault / "one.md", tmp_path / "other.md"):
        p.write_text("sample", encoding="utf-8")
        rows.append(dict(source_path=str(p), evidence_quote="sample", source_verified=None))
    verify_local(rows, store.cfg)
    assert [row["source_verified"] for row in rows] == [True, None]


def test_crash_after_main_commit(store):
    pid = add(store)
    with store.connect_usage() as db:
        db.execute("INSERT INTO usage_events(ts,session_id,agent_id,record_id,signal) VALUES('t','s','a',?,'recalled')", (pid,))
        db.execute("CREATE TRIGGER crash BEFORE UPDATE ON usage_events BEGIN SELECT RAISE(ABORT,'stop'); END")
    with pytest.raises(sqlite3.IntegrityError):
        Maintainer(store).run()
    with store.connect_usage() as db:
        db.execute("DROP TRIGGER crash")
    Maintainer(store).run()
    with store.connect_main_ro() as db:
        ids = db.execute("SELECT id FROM records").fetchall()
        assert len(ids) == 1
    with store.connect_usage() as db:
        assert db.execute("SELECT record_id FROM usage_events").fetchone()[0] == ids[0][0]
    with store.connect_staging() as db:
        assert not db.execute("SELECT * FROM proposals").fetchall()


def call(server, name, **kwargs):
    result = asyncio.run(server.call_tool(name, kwargs))
    assert not result.is_error
    return result.structured_content


def test_feedback_scope(config):
    server = create_server_v2(config)
    def ack(agent, session):
        return call(server, "ack_memory", record_ids=["x"], outcome="wrong",
                    session_id=session, agent_id=agent)["newly_recorded"]
    assert [ack("a","s"), ack("a","s"), ack("b","s"), ack("a","t")] == [1,0,1,1]


def test_task_feedback_keeps_exposure_outcome_and_evidence_separate(store, config):
    for i in range(6):
        add(store, f"outcome fixture {i}")
    add(store, "outcome fixture foreign", project="B")
    maint = Maintainer(store)
    maint.run()
    server = create_server_v2(config)
    scope = dict(agent_id="client1", session_id="run-1", project="A", task_id="task-1")
    baseline = Retriever(store)._recall_single("outcome fixture", project="A")
    hits = call(server, "recall", query="outcome fixture", **scope)
    assert hits["outcome_tracking"] == {"status": "recorded", "exposed": 6}
    assert [h["id"] for h in hits["items"]] == [h["id"] for h in baseline]
    ids = [h["id"] for h in hits["items"]]

    def ack(i, outcome, evidence_kind=None, evidence_ref=None, **overrides):
        return call(server, "ack_memory", record_ids=[ids[i]], outcome=outcome,
                    evidence_kind=evidence_kind, evidence_ref=evidence_ref, **(scope | overrides))

    assert not ack(0, "helpful")["ok"]
    assert not ack(0, "helpful", "verified_task_result", "https://example.invalid/private")["ok"]
    assert not ack(0, "wrong")["ok"]  # Cannot mix legacy and measured outcomes.
    for overrides in ({"agent_id": "client2"}, {"session_id": "run-2"},
                      {"project": "B"}, {"task_id": "task-2"}):
        assert ack(0, "unused", "not_applied", **overrides)["not_exposed"] == 1
    assert not ack(0, "unused", "not_applied", session_id="default")["ok"]

    with ThreadPoolExecutor(4) as pool:
        concurrent = list(pool.map(lambda _: ack(0, "helpful", "verified_task_result", "test-run.17"), range(8)))
    assert sum(row["newly_recorded"] for row in concurrent) == 1
    assert sum(row["deduplicated"] for row in concurrent) == 7
    assert ack(0, "unused", "not_applied")["conflicting"] == 1
    for i, (outcome, evidence, ref) in enumerate((
        ("unused", "not_applied", None), ("misleading", "user_confirmation", "review.2"),
        ("stale", "verified_task_result", "test-run.18"), ("unknown", "insufficient", None),
    ), 1):
        assert ack(i, outcome, evidence, ref)["newly_recorded"] == 1
    assert call(server, "recall", query="outcome fixture", **scope)["outcome_tracking"]["exposed"] == 6
    with closing(store.connect_usage()) as db:
        assert db.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM task_feedback").fetchone()[0] == 6
    assert not maint.run().negative_flagged_ids
    after = Retriever(store)._recall_single("outcome fixture", project="A")
    assert [(h["id"], h["score"], h["tier"]) for h in after] == [(h["id"], h["score"], h["tier"]) for h in baseline]
    fb = next(iter(report(store.cfg).values()))["task_feedback"]
    assert (fb["exposed"], fb["rated"], fb["known"], fb["unrated"]) == (6, 5, 4, 1)
    assert fb["outcomes"] == dict.fromkeys(("helpful", "unused", "misleading", "stale", "unknown"), 1)
    assert fb["helpful_over_known"] == fb["misleading_over_known"] == 0.25
    assert fb["mean_assessment_delay_seconds"] >= 0
    assert not {"actor", "project", "session_id", "evidence_ref"} & fb.keys()
    assert not ack(4, "misleading")["ok"]
    with ThreadPoolExecutor(4) as pool:
        upgrades = list(pool.map(lambda _: ack(4, "misleading", "verified_task_result", "test-run.19"), range(8)))
    assert sum(row["resolved_unknown"] for row in upgrades) == 1
    assert sum(row["newly_recorded"] for row in upgrades) == 0
    assert sum(row["deduplicated"] for row in upgrades) == 7
    assert ack(4, "unknown", "insufficient")["conflicting"] == 1
    assert ack(4, "unused", "not_applied")["conflicting"] == 1
    fb = next(iter(report(store.cfg).values()))["task_feedback"]
    assert (fb["exposed"], fb["rated"], fb["known"], fb["unrated"]) == (6, 5, 5, 1)
    assert fb["outcomes"]["misleading"] == 2 and fb["outcomes"]["unknown"] == 0
    assert fb["misleading_over_known"] == 0.4
    assert ack(5, "unknown", "insufficient")["newly_recorded"] == 1
    assert ack(5, "unused", "not_applied")["resolved_unknown"] == 1


def test_task_feedback_matches_original_provisional_id_and_restore(store, config, tmp_path):
    from core.recovery import restore
    pid = add(store, "outcome visible staging")
    server = create_server_v2(config)
    scope = dict(agent_id="client1", session_id="run-1", project="A", task_id="task-1")
    r = call(server, "recall", query="outcome visible staging", **scope)
    assert r["items"][0]["id"] == pid
    Maintainer(store).run()
    assert call(server, "ack_memory", record_ids=[pid], outcome="unused", evidence_kind="not_applied", **scope)["ok"]
    restore(daily_snapshot(store.cfg), tmp_path / "restored")
    from dataclasses import replace
    restored = tmp_path / "restored/data/usage.sqlite"
    assert next(iter(report(replace(store.cfg, usage_db=restored)).values()))["task_feedback"]["rated"] == 1


def test_handoff_compare_and_export(config, monkeypatch):
    server = create_server_v2(config)
    def save(expected):
        return call(server, "save_handoff", project="p", content="test record", expected_updated_at=expected)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(save, ["absent", "absent"]))
    assert sum(r["ok"] for r in results) == 1
    stamp = next(r["updated_at"] for r in results if r["ok"])
    def fail(_):
        raise OSError("simulated")
    monkeypatch.setattr(ViewCompiler, "compile_all", fail)
    updated = save(stamp)
    assert updated["ok"] and not updated["views_updated"]
    assert not save(stamp)["ok"]


def test_queue_minimal(store):
    q = open_local_queue_store(store.cfg)
    assert q.cfg.staging_db.exists() and not q.cfg.main_db.exists() and not q.cfg.usage_db.exists()


def test_unchanged_snapshot_and_restore(store, tmp_path, monkeypatch):
    add(store)
    Maintainer(store).run()
    from types import SimpleNamespace
    monkeypatch.setattr("sync_vps_memory.subprocess.run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=b'{"skipped":true}\n'))
    assert pull_from_vps(store.cfg, {"ssh_host":"dummy","ssh_key":"dummy"})["skipped"]
    today = daily_snapshot(store.cfg)
    assert (today / ".complete").exists()
    for i in range(1,9):
        daily_snapshot(store.cfg, datetime.now()+timedelta(days=i))
    days = sorted(today.parent.iterdir())
    assert len(days) == 7
    restored = tmp_path / "restored"
    shutil.copytree(days[-1], restored)
    with sqlite3.connect(restored / "main.sqlite") as db:
        assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 1
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_quality_denominators(store, tmp_path):
    labels = tmp_path / "observations.jsonl"
    labels.write_text('{"date":"2026-11-02","hit":true}\n{"date":"2026-11-03","hit":false}\n'
                      '{"date":"2026-12-01","handoff_success":true}\n', encoding="utf-8")
    result = report(store.cfg, labels)
    assert result["2026-11"]["manual"]["hit"]["rate"] == 0.5
    assert result["2026-12"]["manual"]["hit"]["rate"] is None


def test_legacy_cursor_and_digest(store, tmp_path):
    root = tmp_path / "sessions"
    root.mkdir()
    path = root / "old.jsonl"
    line = json.dumps(dict(role="user", text="请记住每次发版前必须先跑 ruff check。")) + "\n"
    path.write_text(line * 2, encoding="utf-8")
    with store.connect_staging() as db:
        db.execute("CREATE TABLE ingest_cursors(source_path TEXT PRIMARY KEY,last_line INTEGER,updated_at TEXT)")
        db.execute("INSERT INTO ingest_cursors VALUES(?,1,'old')", (str(path.resolve()),))
    assert codex.collect_codex(store, root=root)["turns_seen"] == 1
    assert codex.collect_codex(store, root=root)["turns_seen"] == 0
    with store.connect_staging() as db:
        assert tuple(db.execute("SELECT last_line,length(tail) FROM ingest_cursors").fetchone()) == (2, 16)


def test_vector_without_numpy(store, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "numpy", None)
    emb = LocalEmbedder(enabled=True, embed_fn=lambda texts: [[1., 0.] for _ in texts])
    add(store)
    Maintainer(store, emb).run()
    r = Retriever(store, emb)
    assert r._recall_single("zzzz")[0]["content"] == "alphatest"
    assert r._vec_cache_np is None


def test_session_source_local(store, tmp_path, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    logs = tmp_path / ".codex" / "sessions"
    logs.mkdir(parents=True)
    text = "请记住每次发版前必须先跑 ruff check。"
    path = logs / "demo.jsonl"
    path.write_text(json.dumps({"role":"user","text":text})+"\n", encoding="utf-8")
    queue = open_local_queue_store(store.cfg)
    assert codex.collect_codex(queue, root=logs)["accepted"] == 1
    result = [{"source_path":"session://codex_demo", "evidence_quote":text, "source_verified":None}]
    verify_local(result, store.cfg)
    assert result[0]["source_verified"] is True


def test_safe_sync_failure_exit(store, config, monkeypatch):
    import sync_vps_memory as sync
    monkeypatch.setattr(sync, "_load_target_cfg", lambda _: {})
    monkeypatch.setattr(sync, "push_local_sessions", lambda *_: {"ok":True})
    monkeypatch.setattr(sync, "pull_from_vps", lambda *a, **k: {"ok":True})
    monkeypatch.setattr("sys.argv", ["sync_vps_memory.py", "sync", "--config", str(config)])
    assert sync.main() == 0
    stamp = store.cfg.data_dir / "sync-health.json"
    first = json.loads(stamp.read_text())["last_success"]
    monkeypatch.setattr(sync, "push_local_sessions", lambda *_: {"ok":False})
    assert sync.main() == 1
    result = json.loads(stamp.read_text())
    assert result["ok"] is False and result["last_success"] == first

def test_dry_run_preserves_last_receipt(store):
    add(store)
    receipt = store.cfg.data_dir / "nightly-receipt.json"
    receipt.write_text("previous", encoding="utf-8")
    assert Maintainer(store).run(dry_run=True).dry_run
    assert receipt.read_text(encoding="utf-8") == "previous"


def test_replaced_mirror_without_revision(store):
    emb = LocalEmbedder(enabled=True, embed_fn=lambda texts: [[1., 0.] for _ in texts])
    add(store)
    Maintainer(store, emb).run()
    r = Retriever(store, emb)
    assert r._recall_single("zzzz")
    with store.connect_main_rw() as db:
        for op in ("INSERT", "UPDATE", "DELETE"):
            db.execute(f"DROP TRIGGER records_{op}")
        db.execute("DROP TABLE record_revision")
        db.execute("UPDATE records SET tier='cold'")
    assert not r._recall_single("zzzz")

def test_withdrawn_while_embedding(store):
    pid = add(store)
    def withdraw(texts):
        with store.connect_staging() as db:
            db.execute("DELETE FROM proposals WHERE id=?", (pid,))
        return [[1., 0.] for _ in texts]
    result = Maintainer(store, LocalEmbedder(enabled=True, embed_fn=withdraw)).run()
    assert result.promoted_count == 0
    assert not Retriever(store)._recall_single("alphatest")


def test_parallel_maintenance(store):
    from threading import Barrier
    add(store)
    barrier = Barrier(2)
    def embed(texts):
        barrier.wait(timeout=10)
        return [[1., 0.] for _ in texts]
    def run(_):
        return Maintainer(store, LocalEmbedder(enabled=True, embed_fn=embed)).run().promoted_count
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(run, range(2))) == [0, 1]
    with store.connect_main_ro() as db:
        assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 1


def test_late_ack_resolves_and_deduplicates(store, config):
    pid = add(store)
    Maintainer(store).run()
    with store.connect_main_ro() as db:
        rid = db.execute("SELECT id FROM records").fetchone()[0]
    server = create_server_v2(config)
    for key, expected in ((pid,1), (rid,0)):
        result = call(server, "ack_memory", record_ids=[key], session_id="retry", outcome="used")
        assert result["newly_recorded"] == expected
    with store.connect_usage() as db:
        assert db.execute("SELECT record_id FROM usage_events").fetchone()[0] == rid


def test_legacy_handoff_history(store, config):
    with store.connect_main_rw() as db:
        db.execute("INSERT INTO handoffs VALUES ('one','old','yesterday',5)")
    with store.connect_staging() as db:
        db.execute("INSERT INTO handoffs VALUES ('two','other','today',1)")
    server = create_server_v2(config)
    assert call(server, "health")["handoffs"] == 2
    assert not call(server, "save_handoff", project="one", content="new", expected_updated_at="absent")["ok"]
    assert call(server, "save_handoff", project="one", content="new", expected_updated_at="yesterday")["version"] == 6
    with store.connect_staging() as db:
        assert db.execute("SELECT content FROM handoff_history").fetchone()[0] == "old"


def test_forget_rolls_back_and_retries(store):
    add(store)
    Maintainer(store).run()
    ledger = TombstoneLedger(store)
    with store.connect_main_ro() as db:
        rid = db.execute("SELECT id FROM records").fetchone()[0]
    with store.connect_staging() as db:
        db.execute("CREATE TRIGGER fail BEFORE INSERT ON tombstones BEGIN SELECT RAISE(ABORT,'stop'); END")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.forget_record(rid)
    assert Retriever(store)._recall_single("alphatest")[0]["id"] == rid
    with store.connect_staging() as db:
        db.execute("DROP TRIGGER fail")
    assert ledger.forget_record(rid) == ledger.forget_record(rid)
    assert len(ledger.list_active()) == 1


def test_restore_refuses_corrupt_or_existing_destination(store, tmp_path):
    from core.recovery import restore
    add(store)
    Maintainer(store).run()
    snapshot = daily_snapshot(store.cfg)
    target = tmp_path / "drill"
    assert restore(snapshot, target)["views"] == 7
    with pytest.raises(FileExistsError):
        restore(snapshot, target)
    with sqlite3.connect(snapshot / "main.sqlite") as db:
        db.execute("DELETE FROM records_fts")
    db.close()
    invalid = tmp_path / "invalid"
    with pytest.raises(ValueError, match="FTS"):
        restore(snapshot, invalid)
    assert not invalid.exists()


def test_snapshot_requires_complete_ledger(store, tmp_path):
    from core.recovery import restore
    add(store)
    Maintainer(store).run()
    with store.connect_main_ro() as db:
        rid = db.execute("SELECT id FROM records").fetchone()[0]
    TombstoneLedger(store).forget_record(rid)
    snap = daily_snapshot(store.cfg)
    assert restore(snap, tmp_path / "complete")["tombstones"] == 1
    (snap / "tombstones.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="tombstone"):
        restore(snap, tmp_path / "partial")


def test_literal_and_title_scope(store):
    add(store, "alphatest")
    add(store, "betatest", "B")
    Maintainer(store).run()
    with store.connect_main_rw() as db:
        db.execute("UPDATE records SET title='project_100% done'")
    r = Retriever(store)
    assert r.search_sources("%")["count"] == 0
    assert r.search_sources("_")["count"] == 0
    hits = r._recall_single("project_100%", project="A")
    assert [row["content"] for row in hits] == ["alphatest"]
    assert not r._recall_single("project_100%", project="B", kinds=["decision"])


def test_audit_never_logs_usage(store):
    from core.quality import audit
    add(store)
    Maintainer(store).run()
    data = audit(store.cfg)
    assert data["title"]["top1"] == data["prefix"]["top1"] == 1
    with store.connect_usage() as db:
        assert db.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 0


def test_repeated_query_terms_leave_room_for_distinct_clues(store):
    add(store, "寒潮预演采用北侧会场")
    Maintainer(store).run()
    query = "测试 " * 20 + "寒潮预演"
    hits = Retriever(store)._recall_single(query, project="A")
    assert [row["content"] for row in hits] == ["寒潮预演采用北侧会场"]


def test_repeated_maintenance_no_revision_churn(store):
    add(store)
    m = Maintainer(store)
    m.run()
    m.run()
    with store.connect_main_ro() as db:
        rev = db.execute("SELECT rev FROM record_revision").fetchone()[0]
    m.run()
    with store.connect_main_ro() as db:
        assert db.execute("SELECT rev FROM record_revision").fetchone()[0] == rev


def test_mixed_dimensions_and_cache_change(store):
    from core.embeddings import pack_vector
    for label in ("alpha", "beta"):
        add(store, label, label)
    Maintainer(store).run()
    with store.connect_main_rw() as db:
        db.execute("UPDATE records SET entity=project")  # Isolate vector scoring from entity expansion.
        db.execute("UPDATE records SET embedding=? WHERE project='alpha'", (pack_vector([1.,0.]),))
        db.execute("UPDATE records SET embedding=? WHERE project='beta'", (pack_vector([1.,0.,0.]),))
    vec = [1.,0.]
    r = Retriever(store, LocalEmbedder(enabled=True, embed_fn=lambda texts: [vec]))
    assert [x["project"] for x in r._recall_single("unrelated")] == ["alpha"]
    vec.append(0.)
    assert [x["project"] for x in r._recall_single("unrelated")] == ["beta"]


def test_parallel_feedback_exactly_once_per_session(store):
    add(store)
    Maintainer(store).run()
    with store.connect_main_ro() as db:
        rid = db.execute("SELECT id FROM records").fetchone()[0]
    def write(i):
        return store.record_usage([("2026-12-13", f"s{i%12}", "local", rid, "confirmed_used", 0, 0.)])
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(write, range(96))) == 12


def test_old_table_upgrade_before_index(store):
    with store.connect_main_rw() as db:
        db.execute("DROP INDEX idx_live_title")
        db.execute("ALTER TABLE records DROP COLUMN title")
    MemoryStore(store.cfg)
    with store.connect_main_ro() as db:
        assert "title" in {r[1] for r in db.execute("PRAGMA table_info(records)")}
        assert "idx_live_title" in {r[1] for r in db.execute("PRAGMA index_list(records)")}


def test_recall_readonly_mode(store):
    reader = MemoryStore(store.cfg, readonly=True)
    with reader.connect_usage() as db, pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM usage_events")
    with reader.connect_main_rw() as db, pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM records")
    with reader.connect_staging() as db, pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM proposals")


@pytest.mark.parametrize("published", [False, True])
def test_audit_interrupted_publication(store, monkeypatch, published):
    from pathlib import Path
    from core.recovery import restore
    add(store)
    Maintainer(store).run()
    ledger = TombstoneLedger(store)
    with store.connect_main_ro() as db:
        rid = db.execute("SELECT id FROM records").fetchone()[0]
    replace = Path.replace

    def interrupt(path, target):
        if published:
            replace(path, target)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            ledger.forget_record(rid)
    with pytest.raises(ValueError, match="Unpublished"):
        daily_snapshot(store.cfg)
    assert not list(store.cfg.data_dir.parent.rglob(".complete"))
    reopened = TombstoneLedger(store)
    tid = reopened.forget_record(rid)["tombstone_id"]
    assert reopened.restore(tid)
    assert not reopened.restore(tid)
    events = [json.loads(line) for line in ledger.jsonl_path.read_text(encoding="utf-8").splitlines()]
    assert [e["action"] for e in events] == ["forget", "restore"]
    assert restore(daily_snapshot(store.cfg), store.cfg.data_dir.parent / "drill")["active"] == 0


def test_snapshot_rejects_mixed_generations(store, tmp_path):
    from core.recovery import restore
    add(store)
    Maintainer(store).run()
    before = daily_snapshot(store.cfg)
    with store.connect_main_ro() as db:
        rid = db.execute("SELECT id FROM records").fetchone()[0]
    TombstoneLedger(store).forget_record(rid)
    after = daily_snapshot(store.cfg, datetime.now()+timedelta(days=1))
    shutil.copyfile(before / "main.sqlite", after / "main.sqlite")
    with pytest.raises(ValueError, match="tombstone mismatch"):
        restore(after, tmp_path / "invalid")
    assert not (tmp_path / "invalid").exists()


def test_pattern_audit_checks_restore_state(store, tmp_path):
    from core.recovery import restore
    ledger = TombstoneLedger(store)
    tid = ledger.add_pattern(kind="rule", content="blocked")["tombstone_id"]
    assert ledger.restore(tid)
    snap = daily_snapshot(store.cfg)
    log = snap / "tombstones.jsonl"
    log.write_text(log.read_text(encoding="utf-8").splitlines()[0], encoding="utf-8")
    with pytest.raises(ValueError, match="Incomplete tombstone"):
        restore(snap, tmp_path / "invalid")


def test_inactive_row_never_exposed(store):
    add(store)
    Maintainer(store).run()
    with store.connect_main_rw() as db:
        db.execute("UPDATE records SET status='deleted'")
    r = Retriever(store)
    assert not r._recall_single("alphatest")
    assert not r.search_sources("alphatest")["matches"]
    assert not r.person_graph("alphatest")["records"]


def test_grouped_verification(store):
    folder = store.cfg.obsidian_vault
    folder.mkdir()
    path = folder / "shared.jsonl"
    path.write_text(json.dumps({"a":"测试"}) + "\n" + "broken", encoding="utf-8")
    rows = [dict(source_path=str(path), evidence_quote=q) for q in ("测试", "测试", "absent")]
    verify_local(rows, store.cfg)
    assert [row.get("source_verified") for row in rows] == [True, True, None]
    path.write_text("{}","utf-8")
    verify_local(rows, store.cfg)
    assert rows[-1]["source_verified"] is False


def test_query_replay(store, tmp_path):
    from core.quality import audit
    add(store, "夜间备份保留七天", "A")
    add(store, "夜间备份保留三天", "B")
    Maintainer(store).run()
    with store.connect_main_ro() as db:
        rid = db.execute("SELECT id FROM records WHERE project='A'").fetchone()[0]
    cases = tmp_path / "cases.jsonl"
    cases.write_text("\n".join(json.dumps(dict(query="夜间备份保留多久", project=p, expected_ids=ids))
                              for p, ids in [("A", [rid]), ("C", []), ("B", [])]), encoding="utf-8")
    result = audit(store.cfg, cases)["cases"]
    assert result == dict(n=1, top1=1, top8=1, foreign=0, duplicate_queries=0, negatives=2, false_hits=1)
    with store.connect_usage() as db:
        assert db.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 0


def _interrupt_forget(store, monkeypatch, lost, tmp_path):
    from contextlib import closing
    add(store)
    Maintainer(store).run()
    ledger = TombstoneLedger(store)
    with closing(store.connect_main_ro()) as db:
        rid = db.execute("SELECT id FROM records").fetchone()[0]
    path = getattr(store.cfg, lost + "_db")
    with closing(sqlite3.connect(path)) as live, closing(sqlite3.connect(tmp_path / "before.sqlite")) as before:
        live.backup(before)
        def stop(ids, export_views):
            raise InterruptedError("before cleanup")
        with monkeypatch.context() as patch:
            patch.setattr(ledger, "_finish", stop)
            with pytest.raises(InterruptedError):
                ledger.forget_record(rid, reason="local test")
        # Roll just one file back to its last durable state.
        before.backup(live)
    return rid


@pytest.mark.parametrize("lost", ["main", "staging"])
def test_recover_one_sided_forget(store, monkeypatch, tmp_path, lost):
    from core.recovery import restore
    rid = _interrupt_forget(store, monkeypatch, lost, tmp_path)
    with pytest.raises(RuntimeError, match="writable recovery"):
        MemoryStore(store.cfg, readonly=True)
    with pytest.raises(ValueError, match="Unpublished|Pending forget"):
        daily_snapshot(store.cfg)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: MemoryStore(store.cfg), range(4)))
    reopened = MemoryStore(store.cfg)
    ledger = TombstoneLedger(reopened)
    assert not Retriever(reopened)._recall_single("alphatest")
    assert ledger.match(kind="rule", entity="shared", content="alphatest")["record_id"] == rid
    assert len(ledger.list_active()) == 1
    events = ledger.jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(events) == 1 and json.loads(events[0])["reason"] == "local test"
    assert restore(daily_snapshot(store.cfg), tmp_path / "restored")["active"] == 0
    MemoryStore(store.cfg, readonly=True)


def test_forget_recovery_refuses_changed_record(store, monkeypatch, tmp_path):
    rid = _interrupt_forget(store, monkeypatch, "main", tmp_path)
    with store.connect_main_rw() as db:
        db.execute("UPDATE records SET content='different' WHERE id=?", (rid,))
    with pytest.raises(ValueError, match="changed record"):
        MemoryStore(store.cfg)
    with store.connect_main_ro() as db:
        assert db.execute("SELECT status FROM records WHERE id=?", (rid,)).fetchone()[0] == "active"
    assert not (store.cfg.data_dir / "tombstones.jsonl").exists()
    with store.connect_staging() as db:
        assert db.execute("SELECT count(*) FROM pending_forget").fetchone()[0] == 1


@pytest.mark.parametrize("export_views", [False, True])
def test_process_exit_after_commit(store, config, export_views):
    import subprocess
    import sys
    from pathlib import Path
    add(store)
    Maintainer(store).run()
    with store.connect_main_ro() as db:
        rid = db.execute("SELECT id FROM records").fetchone()[0]
    view = ViewCompiler(store).compile_all()["SOUL.md"]
    assert "alphatest" in view.read_text(encoding="utf-8")
    child = '''
import os
import sys
from core.cli_commands import main
from core.tombstone import TombstoneLedger
TombstoneLedger._finish = lambda *args: os._exit(23)
main()
'''
    command = [sys.executable, "-B", "-c", child, "forget", rid, "--config", str(config)]
    if not export_views:
        command.append("--no-export")
    assert subprocess.run(command, cwd=Path(__file__).resolve().parents[1], timeout=30).returncode == 23
    recovered = MemoryStore(store.cfg)
    assert not Retriever(recovered)._recall_single("alphatest")
    for path in (view, store.cfg.obsidian_vault / "millerled-memory-views" / view.name):
        assert ("alphatest" in path.read_text(encoding="utf-8")) != export_views
    assert len(TombstoneLedger(recovered).list_active()) == 1


def test_provisional_top_k_stable_under_ties(store):
    with store.connect_staging() as db:
        db.executemany('''INSERT INTO proposals
            (id,content_hash,kind,content,tokens,source_agent,session_id,route_tier,distinct_agents,created_at)
            VALUES (?,?,'rule',?,?,'test','s','T1_PROVISIONAL','[]','2026-12-13')''',
            [(str(i), str(i), str(i), "alpha beta" if i >= 64 else "alpha") for i in range(96)])
    r = Retriever(store)
    for limit in (1, 2, 8, 40):
        hits = r._recall_single("alpha beta", top_k=limit)
        assert [h["id"] for h in hits] == [str(i) for i in [*range(64, 96), *range(64)][:limit]]


def test_failed_view_export_retried_on_restart(store, monkeypatch):
    add(store)
    Maintainer(store).run()
    view = ViewCompiler(store).compile_all()["SOUL.md"]
    assert "alphatest" in view.read_text(encoding="utf-8")
    with store.connect_main_ro() as db:
        rid = db.execute("SELECT id FROM records").fetchone()[0]

    def fail(*args):
        raise OSError("view unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(ViewCompiler, "compile_all", fail)
        with pytest.raises(OSError, match="view unavailable"):
            TombstoneLedger(store).forget_record(rid, export_views=True)
    MemoryStore(store.cfg)
    assert "alphatest" not in view.read_text(encoding="utf-8")
    assert len(TombstoneLedger(store).jsonl_path.read_text(encoding="utf-8").splitlines()) == 1


def _graph_fixture(store):
    with store.connect_main_rw() as db:
        db.executemany("INSERT INTO entities VALUES (?,?, 'person')",
                       [("a","Ava"), ("b","Ben"), ("c","Cam"), ("d","Dan"), ("x","Ava"), ("alias","Avie")])
        db.executemany("INSERT INTO aliases VALUES (?,?, 'test')", [("alias","a"), ("x","a")])
        for rid, project, entities in [("one","A","ab"), ("two","A","bc"), ("three","A","cd"),
                                       ("other","B","xb"), ("gone","A","ad")]:
            db.execute("""INSERT INTO records(id,kind,content,tokens,project,valid_from,created_at,observed_at)
                          VALUES (?,'event',?,'',?,'2026','2026',?)""", (rid, rid, project, rid))
            db.executemany("INSERT INTO record_entities VALUES (?,?)", [(rid, eid) for eid in entities])
        db.execute("UPDATE records SET status='deleted',valid_to='2026' WHERE id='gone'")


def test_graph_scope_and_hops(store):
    _graph_fixture(store)
    r = Retriever(store)
    one = r.person_graph("Ava", project="A")
    assert one["seed_ids"] == ["a"]
    assert {e["id"] for e in one["entities"]} == {"a", "b", "alias"}
    assert [v["id"] for v in one["records"]] == ["one"]
    two = r.person_graph("Avie", project="A", hops=2)
    assert [v["id"] for v in two["records"]] == ["one", "two"]
    assert {e["id"] for e in two["entities"]} == {"a", "b", "alias", "c"}
    assert len(r.person_graph("Avie", project="A", hops=2, limit=1)["records"]) == 1
    empty = r.person_graph("Ava", project="C")
    assert not any(empty[k] for k in ("records", "entities", "seed_ids"))
    assert not r.person_graph("Avie", project="B")["records"]
    from core.quality import audit
    assert audit(store.cfg)["people"] == dict(n=6, missing=0, foreign=0, duplicate_queries=0)


@pytest.mark.parametrize("term", ["%", "_", "A_a"])
def test_graph_literal_characters(store, term):
    _graph_fixture(store)
    result = Retriever(store).person_graph(term)
    assert not any(result[k] for k in ("records", "entities", "seed_ids"))


def test_source_chunk_boundary_and_grouped_reads(store, monkeypatch):
    from pathlib import Path
    vault = store.cfg.obsidian_vault
    vault.mkdir()
    source = vault / "note.md"
    source.write_text("x" * 69997 + "跨块引句" + "z" * 70000, encoding="utf-8")
    quotes = ["跨块引句", "引句", "不存在", "z" * 70000, "x"]
    rows = [dict(source_path=str(source), evidence_quote=q) for q in quotes]
    opened = []
    original = Path.open

    def tracked(path, *args, **kwargs):
        opened.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracked)
    verify_local(rows, store.cfg)
    assert [r["source_verified"] for r in rows] == [True, True, False, True, True]
    assert opened == [source]


def test_graph_deleted_only_and_tag_do_not_expand(store):
    _graph_fixture(store)
    with store.connect_main_rw() as db:
        db.execute("UPDATE entities SET type='topic' WHERE id='b'")
        db.execute("UPDATE records SET status='deleted',valid_to='2026' WHERE id='three'")
    r = Retriever(store)
    assert [v["id"] for v in r.person_graph("Avie", project="A", hops=2)["records"]] == ["one"]
    result = r.person_graph("Dan", project="A")
    assert not any(result[k] for k in ("records", "seed_ids", "entities"))


def test_common_terms_keep_the_answer_before_entity_context(store, config):
    # Both topics appear in half the corpus, giving a tiny (but valid) BM25 score.
    gate = WriteGate(store)
    for project, days in (("A", 3), ("B", 5)):
        for slot, text in (("backup", f"夜间备份保留{days}天"), ("ship", "发布窗口固定每周五晚上")):
            gate.propose(project=project, kind="workflow", entity="service", slot_key=slot,
                         content=text, session_id=f"cc_{slot}", source_agent="client1")
    assert Maintainer(store).run().promoted_count == 4
    server = create_server_v2(config)
    for query, answer in (("备份保留多久", "夜间备份保留3天"), ("发布窗口", "发布窗口固定每周五晚上")):
        for limit in (1, 8):
            items = call(server, "recall", query=query, project="A", agent_id="client2",
                         session_id="codex_next", top_k=limit)["items"]
            assert items[0]["content"] == answer
            assert [r["project"] for r in items] == ["A"] * min(limit, 2)
            if limit > 1:
                assert items[0]["score"] >= items[1]["score"]
                assert items[0]["id"] != items[1]["id"]


def test_rewrites_do_not_turn_repeated_context_into_a_direct_hit(store):
    from core.query_rewriter import QueryRewriter
    for text in ("unrelated", "alpha", "beta", "gamma"):
        add(store, text)
    Maintainer(store).run()
    rw = QueryRewriter(enabled=True, rewrite_fn=lambda *_: ["alpha", "beta", "gamma"])
    hits = Retriever(store, rewriter=rw).recall("missing", project="A", agent_id="client",
                                                session_id="followup", top_k=4)
    assert [h["content"] for h in hits] == ["alpha", "beta", "gamma", "unrelated"]
    assert [bool(h.get("entity_hop")) for h in hits] == [False, False, False, True]
    assert hits[-1]["score"] <= hits[-2]["score"]


def test_owned_connections_closed_and_borrowed_transaction_untouched(store, monkeypatch):
    # Retain references: the connection must close on exit, not during garbage collection.
    opened = []
    connect = store._connect

    def track(*args, **kwargs):
        db = connect(*args, **kwargs)
        opened.append(db)
        return db

    monkeypatch.setattr(store, "_connect", track)
    gate = WriteGate(store)
    with closing(store.connect_staging()) as db:
        db.execute("BEGIN IMMEDIATE")
        gate.propose(kind="rule", content="discarded", source_agent="test", session_id="s", transaction=db)
        assert db.in_transaction
        db.rollback()
    with pytest.raises(RuntimeError, match="cancel batch"), db_session(store.connect_staging) as batch:
        gate.propose(kind="rule", content="aborted", source_agent="test", session_id="s", transaction=batch)
        raise RuntimeError("cancel batch")
    add(store)
    assert Maintainer(store).run().promoted_count == 1
    assert not TombstoneLedger(store).match(kind="rule", entity="shared", content="unused")
    with closing(store.connect_staging_ro()) as stage, pytest.raises(sqlite3.OperationalError, match="readonly"):
        stage.execute("DELETE FROM proposals")
    for db in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db.execute("SELECT 1")
