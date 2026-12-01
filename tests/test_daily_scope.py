"""Synthetic scope and resume regressions for daily memory maintenance."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "engine_sources" / "scripts" / "daily_memory.py"
ROOT = SCRIPT.parents[2]
sys.path[:0] = [str(ROOT / "engine" / "scripts"), str(ROOT / "engine" / "memory-hub")]
sys.path.insert(0, str(SCRIPT.parent))
spec = spec_from_file_location("daily_memory_under_test", SCRIPT)
daily_memory = module_from_spec(spec)
spec.loader.exec_module(daily_memory)


class FakeHub:
    def __init__(self, _config):
        self.config = {"hermes_batches": 8}
        self.calls = 0

    def daily(self, _batches):
        self.calls += 1
        return {"status": "ok"}


class FakeHarvester:
    outcome = {"status": "ok"}
    calls = 0
    modes = []

    def __init__(self, _home, max_batches, semantic):
        self.max_batches = max_batches
        self.modes.append(semantic)

    def run(self):
        type(self).calls += 1
        return dict(type(self).outcome)


class DailyScopeTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        FakeHarvester.calls = 0
        FakeHarvester.modes = []
        FakeHarvester.outcome = {"status": "ok"}
        self.hub = FakeHub(None)
        self.patches = [
            patch.object(daily_memory, "MemoryHub", return_value=self.hub),
            patch.object(daily_memory, "Harvester", FakeHarvester),
            patch.object(daily_memory.manager, "configure"),
            patch.object(daily_memory.manager, "reconcile_sources", return_value={"applied": True, "stale_count": 0}),
            patch.object(daily_memory.manager, "memory_health", return_value={"status": "ok"}),
            patch.object(daily_memory.manager, "close_memory"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def run_daily(self, **kwargs):
        return daily_memory.daily(self.temp.name, None, **kwargs)

    def test_knowledge_only_receipt_does_not_deduplicate_full_scope(self):
        self.run_daily(skip_harvest=True, skip_semantic=True)
        result, code = self.run_daily()
        self.assertEqual((result["status"], code), ("ok", 0))
        self.assertEqual(set(result["requested_phases"]), {"knowledge", "hermes", "semantic"})
        self.assertEqual(FakeHarvester.calls, 1)
        self.assertEqual(FakeHarvester.modes, [True])

    def test_markdown_only_disables_harvester_semantic_layer(self):
        result, code = self.run_daily(skip_semantic=True)
        self.assertEqual((result['status'], code), ('ok', 0))
        self.assertEqual(FakeHarvester.modes, [False])
        self.assertEqual(set(result['requested_phases']), {'knowledge', 'hermes'})
        daily_memory.manager.configure.assert_not_called()

    def test_same_completed_scope_deduplicates(self):
        first, _ = self.run_daily()
        second, code = self.run_daily()
        self.assertEqual(first["status"], "ok")
        self.assertEqual((second["status"], code), ("already_completed_today", 0))
        self.assertEqual(FakeHarvester.calls, 1)

    def test_pending_harvest_records_backlog_and_resumes(self):
        FakeHarvester.outcome = {"status": "pending", "remaining": 2}
        result, code = self.run_daily()
        self.assertEqual((result["status"], code), ("backlog", 2))
        FakeHarvester.outcome = {"status": "ok"}
        resumed, resumed_code = self.run_daily()
        self.assertEqual((resumed["status"], resumed_code), ("ok", 0))
        self.assertEqual(FakeHarvester.calls, 2)


if __name__ == "__main__":
    unittest.main()
