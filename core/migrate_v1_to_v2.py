"""One-shot idempotent migration from legacy Hermes memory.sqlite (v0.74.0) to decoupled v2 main.sqlite."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from core.compiler import ViewCompiler
from core.config import MemoryConfig
from core.maintainer import Maintainer
from core.retrieval import tokenize_bilingual
from core.store import MemoryStore
from core.tombstone import TombstoneLedger


def migrate_v1_to_v2(legacy_db: Path, cfg: MemoryConfig, *, compute_vectors: bool = True) -> dict:
    if not legacy_db.is_file():
        raise FileNotFoundError(f"Legacy DB not found: {legacy_db}")

    store = MemoryStore(cfg)
    tombstones = TombstoneLedger(store)
    skipped_tombstones = 0
    src = sqlite3.connect(f"{legacy_db.as_uri()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row

    # 1. Entities & Aliases
    entities = [(r["id"], r["label"], r["type"]) for r in src.execute("SELECT id, label, type FROM entities").fetchall()]
    ent_label_map = {eid: lbl for eid, lbl, _ in entities}
    aliases = [(r["from_id"], r["to_id"], r["confirmation_source"] or "") for r in src.execute("SELECT from_id, to_id, confirmation_source FROM aliases").fetchall()]

    # 2. Sources path lookup
    src_paths = {r["id"]: r["path"] for r in src.execute("SELECT id, path FROM sources").fetchall()}

    # 3. Handoffs
    handoffs = [(r["project"], r["content"], r["updated_at"]) for r in src.execute("SELECT project, content, updated_at FROM handoffs").fetchall()]

    # 4. Records
    rec_rows = src.execute(
        "SELECT id, source_id, kind, title, payload, status, occurred_at, observed_at, recorded_at, project FROM records"
    ).fetchall()

    v2_records = []
    v2_fts = []
    v2_rec_ents = []

    for r in rec_rows:
        payload = json.loads(r["payload"] or "{}")
        stmt = (payload.get("statement") or r["title"] or "").strip()
        if not stmt:
            continue
        ev_list = payload.get("evidence") or []
        ev0 = ev_list[0] if ev_list and isinstance(ev_list[0], dict) else {}
        quote = (ev0.get("quote") or "").strip()
        ev_start = int(ev0.get("start")) if isinstance(ev0.get("start"), int) else -1
        ev_end = int(ev0.get("end")) if isinstance(ev0.get("end"), int) else -1
        spath = src_paths.get(r["source_id"], "")

        ent_ids = [eid for eid in (payload.get("entities") or []) if eid in ent_label_map]
        ent_labels = [ent_label_map[eid] for eid in ent_ids]
        first_ent = ent_labels[0] if ent_labels else ""
        proj = (r["project"] or "").strip()
        title = (r["title"] or "").strip()
        obs = (r["observed_at"] or r["recorded_at"] or "")[:10]
        created = r["recorded_at"] or r["observed_at"] or "2026-01-01T00:00:00+00:00"

        is_sup = r["status"] == "superseded"
        v2_status = "superseded" if is_sup else "active"
        valid_to = created if is_sup else None
        tier = "cold" if is_sup else "hot"
        freshness = 0.15 if is_sup else 1.0
        pinned = 1 if (not is_sup and r["kind"] in ("rule", "constraint")) else 0

        toks = tokenize_bilingual(" ".join([proj, title, stmt, " ".join(ent_labels)]))
        if tombstones.match(kind=r["kind"], entity=first_ent, content=stmt, tokens=toks, record_id=r["id"]):
            skipped_tombstones += 1
            continue
        v2_records.append(
            (
                r["id"], r["kind"], first_ent, stmt, toks, quote, "v1-migrated",
                v2_status, pinned, created, valid_to, None, created, obs or None,
                freshness, tier, None, proj, title, spath, ev_start, ev_end, obs, "",
            )
        )
        if not is_sup:
            v2_fts.append((r["id"], toks))
        for eid in ent_ids:
            v2_rec_ents.append((r["id"], eid))

    src.close()

    with store.connect_main_rw() as dst:
        dst.execute("DELETE FROM records_fts")
        dst.executemany(
            """
            INSERT OR REPLACE INTO records
            (id, kind, entity, content, tokens, evidence_quote, source_agent,
             status, pinned, valid_from, valid_to, superseded_by, created_at, last_confirmed_at,
             freshness_score, tier, embedding, project, title, source_path,
             evidence_start, evidence_end, observed_at, slot_key)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            v2_records,
        )
        dst.executemany("INSERT INTO records_fts (id, tokens) VALUES (?, ?)", v2_fts)
        dst.executemany("INSERT OR REPLACE INTO entities (id, label, type) VALUES (?, ?, ?)", entities)
        dst.executemany("INSERT OR REPLACE INTO aliases (from_id, to_id, confirmation_source) VALUES (?, ?, ?)", aliases)
        dst.executemany("INSERT OR IGNORE INTO record_entities (record_id, entity_id) VALUES (?, ?)", v2_rec_ents)
        with store.connect_staging() as stg:
            stg.executemany(
                "INSERT OR REPLACE INTO handoffs (project, content, updated_at, version) VALUES (?, ?, ?, 1)",
                handoffs,
            )

    vec_count = 0
    if compute_vectors and cfg.vector_enabled:
        receipt = Maintainer(store).run(force=True)
        vec_count = receipt.embeddings_computed

    views = ViewCompiler(store).compile_all()
    return {
        "migrated_records": len(v2_records),
        "skipped_tombstones": skipped_tombstones,
        "active_fts_rows": len(v2_fts),
        "entities": len(entities),
        "aliases": len(aliases),
        "record_entities": len(v2_rec_ents),
        "handoffs": len(handoffs),
        "embeddings_computed": vec_count,
        "views_written": list(views.keys()),
        "main_db": str(cfg.main_db),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--legacy-db",
        type=Path,
        default=Path(r"C:\Users\32909\AppData\Local\hermes\memory-hub\memory.sqlite"),
    )
    ap.add_argument("--config", default=None)
    ap.add_argument("--no-vectors", action="store_true")
    args = ap.parse_args()
    cfg = MemoryConfig.load(args.config)
    res = migrate_v1_to_v2(args.legacy_db, cfg, compute_vectors=not args.no_vectors)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
