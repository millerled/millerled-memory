"""Build a source-only ZIP from the installed Memory Hub and local adapters."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from snapshot_engine import snapshot


ROOT = Path(__file__).resolve().parent
ARTIFACTS = ("memory_mcp.py", "memoryctl.py", "snapshot_engine.py", "package_memory.py",
             "memory_snapshot.py", "memory_sensitive.py", "memory_quote_context.py",
             "resident_profile.py", "smoke_resident_profile.py",
             "requirements.txt", "smoke_test.py", "README-module.md",
             "skills/personal-memory/SKILL.md", "memory_hook.py", "smoke_hook.py",
             "memory_diagnostics.py", "memory_recovery.py", "pyproject.toml", "uv.lock", "smoke_recovery.py",
             "session_memory.py", "session_jsonl.py", "session_collect.py", "session_distillation.py",
             "session_approval.py", "session_app_archive.py", "memory_bench.py", "smoke_session.py", "smoke_session_collect.py",
             "benchmark_snapshot_zh.py", "benchmark_session_federation.py", "benchmark_archive_declarations.py",
             "tests/fixtures/snapshot_zh_holdout.json",
             "smoke_archive_approval.py", "smoke_archive_context.py", "smoke_bench.py",
             "smoke_harvest_scope.py", "benchmark_zh_recall.py", "BENCHMARKS.md",
             "hermes_session_sync.py", "hermes_origins.py", "harvest_audit.py", "smoke_hermes_sync.py", "session_reranker.py",
             "structured_memory.py", "smoke_structured.py", "smoke_timeline.py", "memory_rumination.py",
             "memory_review_queue.py", "smoke_review_queue.py",
             "memory_batch_retry.py", "smoke_batch_retry.py", "smoke_workflow_recall.py",
             "smoke_project_scope.py", "memory_handoff.py", "smoke_handoff_update.py",
             "engine_sources/scripts/daily_memory.py", "engine_sources/scripts/auto_harvest_memory.py",
             "engine_sources/memory-hub/memory_hub.py", "engine_sources/memory-hub/memory_views.py",
             "engine_sources/memory-hub/memory_freshness.py",
             "engine_sources/memory-hub/memory_entry_ledger.py", "engine_sources/memory-hub/memory_reading.py",
             "engine_sources/memory-hub/memory_archive_sources.py",
             "engine_sources/memory-hub/memory_source_search.py")


def package(source: Path, destination: Path) -> None:
    with TemporaryDirectory() as temporary:
        staged = Path(temporary)
        snapshot(source, staged / "engine", operations=True)
        with ZipFile(destination, "x", compression=ZIP_DEFLATED) as archive:
            for name in ARTIFACTS:
                archive.write(ROOT / name, name)
            for path in sorted((staged / "engine").rglob("*.py")):
                archive.write(path, path.relative_to(staged).as_posix())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Hermes home directory")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    package(args.source.resolve(), args.destination.resolve())
