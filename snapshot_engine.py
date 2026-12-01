"""Copy the existing Memory Hub source into a new portable directory."""

import argparse
from pathlib import Path
from shutil import copyfile


ENGINE_SOURCES = Path(__file__).resolve().parent / 'engine_sources'
MODULES = {
    "memory-hub": (
        "memory_hub", "memory_views", "memory_freshness", "memory_source_search",
        "memory_reading", "memory_excerpt", "memory_semantics", "wechat_txt_v2", "memory_archive_sources",
        "memory_entry_ledger",
    ),
    "scripts": ("memory_settings", "memory_retrieval", "memory_io", "memory_runtime"),
}

OPERATIONS = {
    "memory-hub": (
        "memory_benchmark", "memory_candidate_context", "memory_candidate_opinion",
        "memory_canvas", "memory_content_quality", "memory_coverage",
        "memory_evaluation", "memory_obsidian_review",
        "memory_person_association_checklist", "memory_person_associations",
        "memory_reading_windows", "memory_review_checklist", "memory_review_journal",
        "memory_review_preview", "wechat_intake",
    ),
    "scripts": (
        "auto_harvest_memory", "daily_memory", "mem0_manager", "memory_benchmark",
        "memory_candidate_context", "memory_candidate_opinion", "memory_content_quality",
        "memory_coverage", "memory_errors", "memory_evaluate", "memory_lifecycle",
        "memory_obsidian_review", "memory_ops", "memory_person_associations",
        "memory_reading_windows", "memory_review_checklist", "memory_review_journal",
        "memory_review_preview", "wechat_memory_export",
    ),
}


def snapshot(source: Path, target: Path, *, operations: bool = False) -> None:
    paths = [Path(directory, f"{module}.py")
             for directory, modules in MODULES.items()
             for module in modules + (OPERATIONS[directory] if operations else ())]
    files = {relative: ENGINE_SOURCES / relative if (ENGINE_SOURCES / relative).is_file()
             else source / relative for relative in paths}
    for directory in MODULES:
        files[Path(directory, 'memory_sensitive.py')] = ENGINE_SOURCES.parent / 'memory_sensitive.py'
        files[Path(directory, 'hermes_origins.py')] = ENGINE_SOURCES.parent / 'hermes_origins.py'
    files[Path('memory-hub', 'memory_quote_context.py')] = ENGINE_SOURCES.parent / 'memory_quote_context.py'
    for origin in files.values():
        if not origin.is_file():
            raise FileNotFoundError(origin)
    target.mkdir(parents=True, exist_ok=False)
    for directory in MODULES:
        (target / directory).mkdir()
    for relative, origin in files.items():
        copyfile(origin, target / relative)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--operations", action="store_true")
    args = parser.parse_args()
    snapshot(args.source.resolve(), args.target.resolve(), operations=args.operations)
