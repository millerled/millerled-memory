"""Offline regression tests for memory freshness, resumable jobs and restore."""

import contextlib
from importlib.util import module_from_spec, spec_from_file_location
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


def load_script(name, path):
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


home = Path(os.environ["LOCALAPPDATA"]) / "hermes"
engine = Path(__file__).resolve().parents[1] / "engine"
sys.path[:0] = [str(engine / "scripts"), str(engine / "memory-hub"),
                str(home / "scripts"), str(home / "memory-hub")]
sys.modules["memory_freshness"] = load_script("memory_freshness", engine / "memory-hub" / "memory_freshness.py")
stage = os.environ.get("MEMORY_MAINTENANCE_STAGE")
review = Path(stage or "D:/deepseekharness/hermes-memory-review")
workbench = Path(stage or "D:/ai-product/workbench")
if stage:
    sys.modules["memory_hub"] = load_script("memory_hub", review / "memory_hub.py")
    sys.modules["memory_ops"] = load_script("memory_ops", review / "memory_ops.py")

from memory_hub import MemoryHub
from memory_ops import backup, verify_backup

nightly = load_script("isolated_nightly", review / "nightly.py")
promote = load_script("isolated_promote", workbench / "promote.py")
drill = load_script("isolated_restore_drill", review / "restore_drill.py")


class MaintenanceTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.root = Path(self.temp.name)
        self.home = self.root / "hermes"
        self.vault = self.root / "live vault"
        self.config = self.home / "memory-hub/config.json"
        self.config.parent.mkdir(parents=True)
        self.source = self.vault / "diary/2026-11-15.md"
        self.source.parent.mkdir(parents=True)
        self.statement = "测试项目在星期日验证了跨客户端记忆。"
        self.source.write_text(self.statement, encoding="utf-8")
        self.config.write_text(json.dumps({
            "vault": str(self.vault),
            "hermes_home": str(self.home),
            "inputs": [{"kind": "diary", "path": "diary", "project": "测试项目"}],
        }), encoding="utf-8")
        self.hub = MemoryHub(self.config, track_references=False)
        self.hub.scan()
        result = self.hub.analyze(1, lambda batch: {
            "entities": [],
            "records": [{
                "kind": "event", "title": self.statement, "statement": self.statement,
                "claim_type": "reported", "entities": [], "occurred_at": None,
                "evidence": [{"unit_id": batch["units"][0]["id"], "quote": self.statement}],
            }],
        })
        self.assertEqual(result["completed_batches"], 1)

    def test_restore_relocates_and_rescans_without_resetting_identity(self):
        self.hub.handoff("测试项目", "项目交接样本")
        self.resident("memories/MEMORY.md", "常驻记忆样本")
        self.resident("memory/harvest_state.json", '{"last_msg_id":1}')
        self.resident("memory/harvest_pending.json", json.dumps({
            "status": "pending", "home": str(self.home), "vault": str(self.vault / "Basic mem--led memory"),
            "since_id": 1, "through_id": 2, "next": 0,
            "batches": [{"session_id": "s2", "messages": [{"id": 2, "role": "user", "content": "测试消息"}]}],
        }))
        self.resident("mem0.json", '{"secret":"never copy"}')
        with contextlib.closing(sqlite3.connect(self.home / "state.db")) as db, db:
            db.execute("create table messages(id integer, session_id text, role text, content text)")
            db.execute("insert into messages values(2,'s2','user','测试消息')")
            db.execute("create table sessions(id text primary key)")
            db.execute("create table session_model_usage(session_id text references sessions(id))")
            db.execute("insert into session_model_usage values('older-session')")
        original = self.hub.query(project="测试项目")[0]
        dest, restored = self.root / "snapshot", self.root / "restored"
        backup(self.home, self.config, dest, active_only=True, session_history=True)
        self.source.write_text("在线原文已经修改", encoding="utf-8")
        receipt = verify_backup(dest, restored)
        self.assertTrue(receipt["session_queue_verified"])
        self.assertEqual(receipt["status"], "degraded")
        self.assertEqual(receipt["orphaned_session_usage_rows"], 1)
        self.assertEqual(receipt["knowledge"]["verified_records"], 1)
        self.assertTrue(receipt["knowledge"]["recall_verified"])
        self.assertTrue(receipt["knowledge"]["handoff_verified"])
        self.assertFalse((restored / "mem0.json").exists())
        self.assertTrue((restored / "memories/MEMORY.md").exists())
        hub = MemoryHub(restored / "memory-hub/config.json", track_references=False)
        self.assertEqual(hub.scan()["sources_changed"], 0)
        record = hub.query(project="测试项目")[0]
        self.assertEqual(record["id"], original["id"])
        self.assertEqual(record["source_id"], original["source_id"])
        self.assertTrue(Path(record["path"]).is_relative_to(restored))
        self.assertEqual(self.hub.query(project="测试项目"), [])

    def resident(self, relative, content):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_promotion_excludes_changed_source_and_keeps_incomplete_extraction_pending(self):
        side = self.root / "promote.sqlite"
        with patch.multiple(promote, HUB=self.hub.database, SIDE=side, OUT=self.root):
            with patch.object(sys, "argv", ["promote.py", "--plan"]):
                promote.main()
            with (patch.object(sys, "argv", ["promote.py", "--extract"]),
                  patch.object(promote, "config_provider", return_value=("example", "", "fake")),
                  patch.object(promote, "call_model", return_value=[])):
                self.assertEqual(promote.main(), 1)
            with contextlib.closing(sqlite3.connect(side)) as db, db:
                rid, state = db.execute("select record_id, claim_state from triage").fetchone()
                self.assertEqual(state, "pending")
                db.execute("update triage set claim_state='done',claim_json='{}'")
                self.assertEqual(len(list(promote.current_claims(db, promote.load_records()))), 1)
                self.source.write_text("已被新证据更改", encoding="utf-8")
                self.assertEqual(list(promote.current_claims(db, promote.load_records())), [])
            self.assertTrue(rid)

    def test_nightly_records_shutdown_progress_and_degraded_exit(self):
        progress = self.root / "nightly-progress.json"
        receipt = self.root / "nightly-receipt.json"
        with patch.multiple(nightly, ACTIVE_RECEIPT=progress, RECEIPT=receipt, LOGS=self.root):
            with patch.object(nightly, "step", side_effect=SystemExit(9)):
                with self.assertRaises(SystemExit):
                    nightly.run()
            interrupted = json.loads(progress.read_text(encoding="utf-8"))
            self.assertEqual((interrupted["status"], interrupted["active_step"]), ("running", "harvest"))
            def fake_step(name, argv, **kwargs):
                return dict(step=name, rc=int(name.startswith("harvest")), optional=kwargs.get("optional", False),
                            tail="", seconds=0)
            with patch.object(nightly, "step", side_effect=fake_step):
                self.assertEqual(nightly.run(), 2)
            report = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "degraded")
            self.assertEqual(report["previous_interrupted"]["active_step"], "harvest")
            self.assertEqual(report["failed_optional"], ["harvest", "harvest-retry"])
            steps = [step["step"] for step in report["steps"]]
            self.assertLess(steps.index("decay"), steps.index("promote-apply"))
            self.assertLess(steps.index("promote-apply"), steps.index("cards-index"))

    def test_nightly_rejects_success_exit_without_valid_result(self):
        result = nightly.step("harvest",
            [sys.executable, "-c", "print('{\"status\":\"already_running\"}')"],
            statuses={"ok", "pending"})
        self.assertEqual(result["rc"], 3)
        self.assertEqual(result["result_status"], "already_running")

    def test_card_support_separates_opposite_claims_and_ignores_import_dates(self):
        positive = {"claim": "我希望在周末安排跑步"}
        negative = {"claim": "我不希望在周末安排跑步"}
        claims = [
            (positive, {"id": "a", "observed": "2026-11-02"}),
            (positive, {"id": "b", "observed": "2026-11-02"}),
            (positive, {"id": "c", "recorded": "2026-11-05"}),
            (positive, {"id": "prop:1", "observed": "2026-11-16"}),
            (negative, {"id": "d", "observed": "2026-11-17"}),
        ]
        yes, proposal, no = promote.cluster_claims(claims)
        self.assertEqual((yes["support"], proposal["support"], no["support"]), (1, 0, 1))
        self.assertTrue(yes["possible_conflict"] and no["possible_conflict"])
        self.assertEqual({yes["state"], no["state"]}, {"observed"})

    def test_archive_drill_can_read_committed_wal_without_touching_live_messages(self):
        state = self.home / "state.db"
        archive = self.root / "thin-archive-test.jsonl.gz"
        content = "会话归档中的测试原文"
        with gzip.open(archive, "wt", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "id": 1, "content": content, "sha256": hashlib.sha256(content.encode()).hexdigest(),
            }) + "\n")
        with contextlib.closing(sqlite3.connect(state)) as db:
            db.execute("pragma journal_mode=wal")
            db.execute("create table messages(id integer primary key, content text)")
            db.execute("insert into messages values (1,'在线精简内容')")
            db.commit()
            with (patch.multiple(drill, STATE_DB=state, REVIEW=self.root),
                  patch.object(sys, "argv", ["restore_drill.py"])):
                self.assertEqual(drill.main(), 0)
            self.assertEqual(db.execute("select content from messages").fetchone()[0], "在线精简内容")


if __name__ == "__main__":
    unittest.main()
