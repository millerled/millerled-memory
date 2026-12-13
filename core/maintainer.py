from __future__ import annotations

import json
import math
import sqlite3
import uuid
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from .embeddings import LocalEmbedder, pack_vector
from .store import MemoryStore
from .tombstone import TombstoneLedger

STATUS_MULT = {
    "active": 1.0,
    "provisional": 0.85,
    "carrier_gone": 0.25,
    "unverifiable": 0.20,
    "superseded": 0.15,
}

DEFAULT_HALF_LIFE = {
    "status": 14.0,
    "event": 60.0,
    "decision": 180.0,
    "workflow": 180.0,
    "preference": 365.0,
    "relation": 365.0,
    "lesson": 365.0,
}

SINGLE_SLOT_KINDS = {"decision", "preference", "status", "workflow"}


@dataclass
class MaintainReceipt:
    run_at: str
    dry_run: bool
    circuit_tripped: bool
    trip_reason: str
    promoted_count: int
    parked_conflict_count: int
    demoted_to_cold_count: int
    total_active_records: int
    embeddings_computed: int
    negative_flagged_ids: list[str]


def _parse_iso(ts: str | None, fallback: datetime) -> datetime:
    if not ts:
        return fallback
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return fallback


def _jaccard(tokens_a: str, tokens_b: str) -> float:
    sa, sb = set(tokens_a.split()), set(tokens_b.split())
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


class Maintainer:
    def __init__(self, store: MemoryStore, embedder: LocalEmbedder | None = None):
        self.store = store
        self.tombstones = TombstoneLedger(store)
        self.embedder = embedder or LocalEmbedder(
            enabled=store.cfg.vector_enabled,
            model_name=store.cfg.vector_model_name,
        )
        decay_cfg = store.cfg.raw.get("decay", {})
        guard_cfg = store.cfg.raw.get("guardrails", {})
        self.half_life = {**DEFAULT_HALF_LIFE, **decay_cfg.get("base_half_life_days", {})}
        self.exempt_kinds = set(decay_cfg.get("exempt_kinds", ["rule", "constraint"]))
        self.rehearsal_cap = float(decay_cfg.get("rehearsal_cap", 3.0))
        self.hot_th = float(decay_cfg.get("hot_threshold", 0.40))
        self.warm_th = float(decay_cfg.get("warm_threshold", 0.15))
        self.max_auto_promote = int(guard_cfg.get("max_auto_promote_per_run", 20))
        self.max_demote_ratio = float(guard_cfg.get("max_demote_ratio_per_run", 0.15))

    def _aggregate_usage(self) -> dict[str, dict]:
        stats: dict[str, dict] = {}
        with self.store.connect_usage() as uconn:
            rows = uconn.execute(
                "SELECT record_id, signal, COUNT(*) AS cnt, MAX(ts) AS latest_ts FROM usage_events GROUP BY record_id, signal"
            ).fetchall()
        for r in rows:
            rec = stats.setdefault(
                r["record_id"],
                {"recalled": 0, "confirmed_used": 0, "judge_helpful": 0, "negative_signal": 0, "last_confirmed_at": None},
            )
            sig = r["signal"]
            if sig in rec:
                rec[sig] = int(r["cnt"])
            if sig in ("confirmed_used", "judge_helpful"):
                prev_ts = rec["last_confirmed_at"]
                if not prev_ts or (r["latest_ts"] and r["latest_ts"] > prev_ts):
                    rec["last_confirmed_at"] = r["latest_ts"]
        return stats

    def compute_freshness(self, record: dict, usage: dict | None, now: datetime) -> tuple[float, str, bool]:
        status = record["status"]
        kind = record["kind"]
        pinned = bool(record["pinned"])
        u = usage or {"recalled": 0, "confirmed_used": 0, "judge_helpful": 0, "negative_signal": 0, "last_confirmed_at": None}

        neg_flagged = u["negative_signal"] >= 2
        if neg_flagged and status == "active":
            return 0.10, "cold", True

        if (pinned or kind in self.exempt_kinds) and status == "active":
            return 1.0, "hot", False

        if record.get("tier") == "cold" and status == "active" and not pinned and (
            str(record.get("slot_key") or "").startswith("archive.") or u["confirmed_used"] == 0
        ):
            return round(min(0.12, float(record.get("freshness_score") or 0.12)), 4), "cold", False

        u_net = max(0.0, 0.2 * u["recalled"] + 1.0 * u["confirmed_used"] + 0.6 * u.get("judge_helpful", 0) - 2.0 * u["negative_signal"])
        h_base = float(self.half_life.get(kind, 90.0))
        h_eff = h_base * min(self.rehearsal_cap, 1.0 + 0.35 * math.log1p(u_net))

        created_dt = _parse_iso(record["created_at"], now)
        observed_dt = _parse_iso(record.get("observed_at"), created_dt)
        base_dt = min(created_dt, observed_dt)
        confirmed_dt = _parse_iso(u["last_confirmed_at"] or record.get("last_confirmed_at"), base_dt)
        anchor_dt = max(base_dt, confirmed_dt)
        delta_days = max(0.0, (now - anchor_dt).total_seconds() / 86400.0)

        m_status = STATUS_MULT.get(status, 0.5)
        score = round((2.0 ** (-delta_days / max(1.0, h_eff))) * m_status, 4)

        if score >= self.hot_th:
            tier = "hot"
        elif score >= self.warm_th:
            tier = "warm"
        else:
            tier = "cold"
        return score, tier, False

    def run(self, *, dry_run: bool = False, force: bool = False) -> MaintainReceipt:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        usage_map = self._aggregate_usage()

        with self.store.connect_main_ro() as mconn:
            active_rows = [dict(r) for r in mconn.execute("SELECT * FROM records WHERE valid_to IS NULL").fetchall()]

        decay_updates: list[tuple[float, str, str | None, str]] = []
        demoted_count = 0
        neg_flagged_ids: list[str] = []
        slot_counts: Counter = Counter(
            (r["kind"], (r.get("project") or "").strip().lower(), (r.get("entity") or "").strip().lower())
            for r in active_rows
        )

        for rec in active_rows:
            u = usage_map.get(rec["id"])
            score, new_tier, neg_flag = self.compute_freshness(rec, u, now)
            if neg_flag:
                neg_flagged_ids.append(rec["id"])
            if rec["tier"] != "cold" and new_tier == "cold":
                demoted_count += 1
            last_conf = (u or {}).get("last_confirmed_at") or rec["last_confirmed_at"]
            decay_updates.append((score, new_tier, last_conf, rec["id"]))

        with self.store.connect_staging() as sconn:
            proposals = [
                dict(p)
                for p in sconn.execute(
                    "SELECT * FROM proposals WHERE route_tier IN ('T1_PROVISIONAL', 'T2_NIGHTLY')"
                ).fetchall()
            ]

        to_promote: list[tuple[dict, str | None]] = []
        to_park_conflict: list[str] = []
        to_drop_tombstone: list[str] = []

        for p in proposals:
            if self.tombstones.match(kind=p['kind'], entity=p.get('entity', ''), content=p['content'], tokens=p.get('tokens')):
                to_drop_tombstone.append(p['id'])
                continue
            conflict_id: str | None = None
            p_ent = (p.get("entity") or "").strip().lower()
            p_proj = (p.get("project") or "").strip().lower()
            p_slot = (p.get("slot_key") or "").strip().lower()
            group_cnt = slot_counts.get((p["kind"], p_proj, p_ent), 0)

            for rec in active_rows:
                r_ent = (rec.get("entity") or "").strip().lower()
                r_proj = (rec.get("project") or "").strip().lower()
                if rec["kind"] != p["kind"] or r_ent != p_ent or r_proj != p_proj:
                    continue
                r_slot = (rec.get("slot_key") or "").strip().lower()
                if p_slot:
                    if r_slot == p_slot:
                        conflict_id = rec["id"]
                        break
                    continue
                if p_ent and p["kind"] in SINGLE_SLOT_KINDS and p["route_tier"] == "T1_PROVISIONAL" and group_cnt == 1 and not r_slot:
                    conflict_id = rec["id"]
                    break
                if _jaccard(rec["tokens"], p["tokens"]) >= 0.45:
                    conflict_id = rec["id"]
                    break

            if conflict_id and p["route_tier"] != "T1_PROVISIONAL":
                to_park_conflict.append(p["id"])
            else:
                to_promote.append((p, conflict_id))

        trip_reason = ""
        demote_ratio = demoted_count / max(1, len(active_rows))
        if not force:
            if len(to_promote) > self.max_auto_promote:
                trip_reason = f"auto_promote_exceeded ({len(to_promote)} > {self.max_auto_promote})"
            elif len(active_rows) >= 10 and demote_ratio > self.max_demote_ratio:
                trip_reason = f"demote_ratio_exceeded ({demote_ratio:.1%} > {self.max_demote_ratio:.1%})"

        tripped = bool(trip_reason)
        effective_dry_run = dry_run or tripped
        embeddings_computed = 0
        promoted_id_map: list[tuple[str, str]] = []

        if not effective_dry_run:
            promo_vecs: list[bytes | None] = [None] * len(to_promote)
            if to_promote and self.embedder.available:
                vecs = self.embedder.embed_texts([f"{p['content'][:32]} {p['content']}".strip() for p, _ in to_promote])
                if vecs:
                    promo_vecs = [pack_vector(v) for v in vecs]
                    embeddings_computed += len(vecs)

            with self.store.connect_main_rw() as mconn:
                mconn.executemany(
                    "UPDATE records SET freshness_score = ?, tier = ?, last_confirmed_at = ? WHERE id = ?",
                    decay_updates,
                )
                for (p, old_id), emb_blob in zip(to_promote, promo_vecs):
                    new_id = f"rec_{uuid.uuid4().hex[:12]}"
                    promoted_id_map.append((p["id"], new_id))
                    if old_id:
                        mconn.execute(
                            "UPDATE records SET status = 'superseded', valid_to = ?, superseded_by = ?, tier = 'cold' WHERE id = ?",
                            (now_iso, new_id, old_id),
                        )
                        mconn.execute("DELETE FROM records_fts WHERE id = ?", (old_id,))
                    pinned = 1 if p["kind"] in self.exempt_kinds else 0
                    mconn.execute(
                        """
                        INSERT INTO records
                        (id, kind, entity, content, tokens, evidence_quote, source_agent,
                         status, pinned, valid_from, created_at, freshness_score, tier, embedding,
                         project, title, observed_at, slot_key, meta_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, 1.0, 'hot', ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            new_id, p["kind"], p["entity"], p["content"], p["tokens"],
                            p["evidence_quote"], p["source_agent"], pinned, now_iso, now_iso, emb_blob,
                            p.get("project") or "", p["content"][:32], now_iso[:10], p.get("slot_key") or "",
                            p.get("meta_json") or "",
                        ),
                    )
                    mconn.execute("INSERT INTO records_fts (id, tokens) VALUES (?, ?)", (new_id, p["tokens"]))

                if self.embedder.available:
                    missing = mconn.execute(
                        "SELECT id, title, content FROM records WHERE valid_to IS NULL AND embedding IS NULL AND tier IN ('hot', 'warm')"
                    ).fetchall()
                    if missing:
                        for start in range(0, len(missing), 64):
                            batch = missing[start : start + 64]
                            vecs = self.embedder.embed_texts([f"{r['title'] or ''} {r['content']}".strip() for r in batch])
                            if vecs:
                                mconn.executemany(
                                    "UPDATE records SET embedding = ? WHERE id = ?",
                                    [(pack_vector(v), r["id"]) for r, v in zip(batch, vecs)],
                                )
                                embeddings_computed += len(vecs)

            # 将已晋升提案在 usage.sqlite 中的信号迁移到正式 record_id
            if promoted_id_map:
                with self.store.connect_usage() as uconn:
                    for old_pid, new_rid in promoted_id_map:
                        uconn.execute(
                            "UPDATE OR IGNORE usage_events SET record_id = ? WHERE record_id = ?",
                            (new_rid, old_pid),
                        )
                        uconn.execute("DELETE FROM usage_events WHERE record_id = ?", (old_pid,))

            with self.store.connect_staging() as sconn:
                if to_drop_tombstone:
                    sconn.executemany("DELETE FROM proposals WHERE id = ?", [(pid,) for pid in to_drop_tombstone])
                if to_promote:
                    sconn.executemany("DELETE FROM proposals WHERE id = ?", [(p["id"],) for p, _ in to_promote])
                if to_park_conflict:
                    sconn.executemany(
                        "UPDATE proposals SET route_tier = 'T3_REVIEW' WHERE id = ?",
                        [(pid,) for pid in to_park_conflict],
                    )
                sconn.execute(
                    "UPDATE proposals SET route_tier = 'T3_REVIEW' WHERE route_tier = 'T1_PROVISIONAL' AND expires_at < ?",
                    (now_iso,),
                )

        receipt = MaintainReceipt(
            run_at=now_iso,
            dry_run=effective_dry_run,
            circuit_tripped=tripped,
            trip_reason=trip_reason,
            promoted_count=len(to_promote),
            parked_conflict_count=len(to_park_conflict),
            demoted_to_cold_count=demoted_count,
            total_active_records=len(active_rows),
            embeddings_computed=embeddings_computed,
            negative_flagged_ids=neg_flagged_ids,
        )
        self._write_receipt(receipt)
        return receipt

    def _write_receipt(self, receipt: MaintainReceipt) -> None:
        out = self.store.cfg.data_dir / "nightly-receipt.json"
        tmp = out.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(asdict(receipt), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(out)
