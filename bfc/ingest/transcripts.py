"""FREE Institutional Earnings Call Transcripts Ingestor (DefeatBeta HuggingFace Parquet).

Streams the open-access US Earnings Call Transcripts Parquet archive
(`defeatbeta/yahoo-finance-data/resolve/main/data/US/stock_earning_call_transcripts.parquet`)
row-group by row-group (bounded RAM), filters to Bud Fox Capital's Security Master,
scores management tone / guidance-raise / uncertainty language, stores full speaker-labeled
transcripts in `earnings_transcripts`, and indexes recent calls into `document_embeddings`
(`pgvector` HNSW) for hybrid semantic search across transcripts + SEC filings.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from bfc.db import Database
from bfc.ingest.sec_intelligence import _vec_literal, chunk_filing_text, embed_text_1536

log = logging.getLogger("bfc.ingest.transcripts")

DEFEATBETA_TRANSCRIPTS_URL = (
    "https://huggingface.co/datasets/defeatbeta/yahoo-finance-data/"
    "resolve/main/data/US/stock_earning_call_transcripts.parquet"
)

_POS_TERMS = (
    "raising our guidance", "raise our guidance", "raised our outlook", "raising our outlook",
    "above our expectations", "exceeded expectations", "record revenue", "accelerating demand",
    "strong momentum", "expanding margins", "margin expansion", "backlog grew", "record backlog",
    "outperformed", "beat expectations", "stronger than expected", "inflection point",
    "robust demand", "pipeline acceleration", "pricing power", "gaining share",
)

_NEG_TERMS = (
    "lowering our guidance", "lower our guidance", "lowered our outlook", "macro headwind",
    "headwinds", "softness", "deceleration", "margin compression", "margin pressure",
    "elongated sales cycles", "cautious outlook", "challenging environment", "inventory digestion",
    "destocking", "tariff", "supply constraint", "uncertain", "uncertainty", "restructuring",
    "layoffs", "impairment", "clinical hold", "slower than expected", "delay",
)

_GUIDANCE_RAISE_TERMS = (
    "raising our guidance", "raise our guidance", "raising full-year", "raising full year",
    "raising our outlook", "raised our guidance", "increasing our guidance", "increase our full-year",
    "above our prior guidance",
)

_SENT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")


def format_transcript_payload(raw_payload: Any) -> tuple[str, int]:
    """Converts a DefeatBeta structured speaker array (or plain text) into clean transcript text."""
    if raw_payload is None:
        return "", 0

    if isinstance(raw_payload, str):
        s = raw_payload.strip()
        return s, 1 if s else 0

    # PyArrow lists/numpy arrays convert cleanly via list(...)
    try:
        items = list(raw_payload)
    except TypeError:
        s = str(raw_payload).strip()
        return s, 1 if s else 0

    speakers: set[str] = set()
    lines: list[str] = []
    for item in items:
        if isinstance(item, dict):
            spk = str(item.get("speaker") or "").strip()
            txt = str(item.get("content") or item.get("text") or "").strip()
            if spk:
                speakers.add(spk)
            if txt:
                lines.append(f"{spk}: {txt}" if spk else txt)
        elif isinstance(item, str) and item.strip():
            lines.append(item.strip())

    return "\n\n".join(lines), len(speakers)


def analyze_transcript_tone(text: str) -> dict[str, Any]:
    """Computes deterministic management tone (-100 to +100), guidance raise flag & key quotes."""
    low = (text or "").lower()
    if len(low) < 100:
        return {
            "tone_score": 0.0,
            "guidance_raised_flag": False,
            "uncertainty_hits": 0,
            "key_quotes_json": [],
        }

    pos_hits = sum(low.count(t) for t in _POS_TERMS)
    neg_hits = sum(low.count(t) for t in _NEG_TERMS)
    unc_hits = low.count("uncertain") + low.count("headwind") + low.count("cautious") + low.count("softness")
    guidance_raised = any(t in low for t in _GUIDANCE_RAISE_TERMS)

    denom = pos_hits + neg_hits + 4.0
    tone_score = round(((pos_hits - neg_hits) / denom) * 100.0, 2)
    tone_score = max(-100.0, min(100.0, tone_score))

    # Extract up to 4 high-signal sentences mentioning guidance, demand, margins, or outlook
    signal_words = ("guidance", "outlook", "margin", "backlog", "demand", "pipeline", "headwind", "accelerating", "fda", "phase 3")
    scored: list[tuple[int, str]] = []
    seen: set[str] = set()
    for sent in _SENT_RE.split(text[:80_000]):
        s_clean = " ".join(sent.split()).strip()
        if len(s_clean) < 85 or len(s_clean) > 360:
            continue
        sl = s_clean.lower()
        k = sl[:55]
        if k in seen or "forward-looking statements" in sl or "safe harbor" in sl:
            continue
        seen.add(k)
        hits = sum(1 for w in signal_words if w in sl)
        if hits >= 2 or any(g in sl for g in _GUIDANCE_RAISE_TERMS):
            scored.append((hits + (2 if any(g in sl for g in _GUIDANCE_RAISE_TERMS) else 0), s_clean))

    scored.sort(key=lambda x: x[0], reverse=True)
    return {
        "tone_score": tone_score,
        "guidance_raised_flag": guidance_raised,
        "uncertainty_hits": int(unc_hits),
        "key_quotes_json": [q for _, q in scored[:4]],
    }


def _download_parquet_if_stale(url: str, dest: Path, max_age_hours: int = 24) -> Path:
    if dest.exists() and dest.stat().st_size > 10_000_000:
        age_hrs = (time.time() - dest.stat().st_mtime) / 3600.0
        if age_hrs <= max_age_hours:
            log.info("Using cached transcripts parquet at %s (%.1fh old)", dest, age_hrs)
            return dest

    tmp = dest.with_suffix(".part")
    log.info("Downloading earnings transcripts parquet from %s -> %s", url, dest)
    with httpx.Client(timeout=180.0, follow_redirects=True) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            with open(tmp, "wb") as f:
                for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
    os.replace(tmp, dest)
    return dest


def ingest_earnings_transcripts(
    db: Database,
    *,
    years: int = 10,
    cache_path: str = "/tmp/defeatbeta_transcripts.parquet",
    embed_recent_quarters: int = 4,
    keep_cache: bool = False,
) -> dict[str, Any]:
    """Downloads & ingests up to `years` of full US earnings call transcripts for our universe."""
    import pyarrow.parquet as pq

    min_year = date.today().year - int(years)
    with db.connection() as conn:
        ticker_to_cid = {
            str(r["ticker"]).upper(): int(r["id"])
            for r in conn.execute(
                "SELECT id, ticker FROM companies WHERE is_active = TRUE AND NOT is_etf AND COALESCE(sector, '') <> 'Crypto'"
            ).fetchall()
        }

    p_path = _download_parquet_if_stale(DEFEATBETA_TRANSCRIPTS_URL, Path(cache_path))
    pf = pq.ParquetFile(p_path)
    col_names = set(pf.schema_arrow.names)
    log.info("Parquet opened: row_groups=%d cols=%s", pf.num_row_groups, sorted(col_names))

    sym_col = "symbol" if "symbol" in col_names else ("ticker" if "ticker" in col_names else None)
    yr_col = "fiscal_year" if "fiscal_year" in col_names else ("year" if "year" in col_names else None)
    q_col = "fiscal_quarter" if "fiscal_quarter" in col_names else ("quarter" if "quarter" in col_names else None)
    dt_col = "report_date" if "report_date" in col_names else ("date" if "date" in col_names else None)
    txt_col = "transcripts" if "transcripts" in col_names else ("content" if "content" in col_names else "transcript")
    if not sym_col or not yr_col or not q_col or txt_col not in col_names:
        raise RuntimeError(f"Unexpected Parquet schema: {sorted(col_names)}")

    read_cols = [c for c in (sym_col, yr_col, q_col, dt_col, txt_col) if c]

    saved = 0
    matched_syms: set[str] = set()
    recent_cutoff_year = date.today().year - max(1, (embed_recent_quarters // 4) + 1)

    for rg_idx in range(pf.num_row_groups):
        table = pf.read_row_group(rg_idx, columns=read_cols)
        rows_dict = table.to_pylist()
        batch: list[tuple[Any, ...]] = []

        for r in rows_dict:
            sym = str(r.get(sym_col) or "").strip().upper()
            cid = ticker_to_cid.get(sym)
            if cid is None:
                continue
            try:
                fy = int(r.get(yr_col) or 0)
                fq = int(r.get(q_col) or 0)
            except (TypeError, ValueError):
                continue
            if fy < min_year or fq not in (1, 2, 3, 4):
                continue

            raw_dt = r.get(dt_col) if dt_col else None
            rep_dt = str(raw_dt)[:10] if raw_dt else None
            if rep_dt and not re.match(r"^\d{4}-\d{2}-\d{2}$", rep_dt):
                rep_dt = None

            text, spk_cnt = format_transcript_payload(r.get(txt_col))
            if len(text) < 400:
                continue
            text_bounded = text[:350_000]
            tone = analyze_transcript_tone(text_bounded)
            matched_syms.add(sym)
            batch.append(
                (
                    cid,
                    sym,
                    fy,
                    fq,
                    rep_dt,
                    spk_cnt,
                    len(text_bounded),
                    tone["tone_score"],
                    tone["guidance_raised_flag"],
                    tone["uncertainty_hits"],
                    json.dumps(tone["key_quotes_json"]),
                    text_bounded,
                )
            )

        if batch:
            # Deduplicate within batch by (cid, fy, fq)
            dedup: dict[tuple[int, int, int], tuple[Any, ...]] = {}
            for item in batch:
                dedup[(item[0], item[2], item[3])] = item
            with db.connection() as conn:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO earnings_transcripts (
                            company_id, ticker, fiscal_year, fiscal_quarter, report_date,
                            speaker_count, char_count, tone_score, guidance_raised_flag,
                            uncertainty_hits, key_quotes_json, transcript_text, source
                        ) VALUES (%s,%s,%s,%s,%s::date,%s,%s,%s,%s,%s,%s::jsonb,%s,'defeatbeta_hf')
                        ON CONFLICT (company_id, fiscal_year, fiscal_quarter) DO UPDATE SET
                            report_date = COALESCE(EXCLUDED.report_date, earnings_transcripts.report_date),
                            speaker_count = EXCLUDED.speaker_count,
                            char_count = EXCLUDED.char_count,
                            tone_score = EXCLUDED.tone_score,
                            guidance_raised_flag = EXCLUDED.guidance_raised_flag,
                            uncertainty_hits = EXCLUDED.uncertainty_hits,
                            key_quotes_json = EXCLUDED.key_quotes_json,
                            transcript_text = EXCLUDED.transcript_text
                        """,
                        list(dedup.values()),
                    )
                conn.commit()
            saved += len(dedup)

    # Index the most recent transcripts into pgvector (`document_embeddings`) for hybrid search
    chunks_saved = index_recent_transcript_embeddings(db, min_year=recent_cutoff_year, limit=1800)

    if not keep_cache:
        try:
            p_path.unlink(missing_ok=True)
        except OSError:
            pass

    return {
        "transcripts_saved": saved,
        "symbols_matched": len(matched_syms),
        "pgvector_chunks_saved": chunks_saved,
        "min_year": min_year,
    }


def index_recent_transcript_embeddings(db: Database, *, min_year: int = 2024, limit: int = 1800) -> int:
    """Chunks & embeds recent earnings call transcripts into `document_embeddings` (pgvector)."""
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT et.company_id, et.ticker, et.fiscal_year, et.fiscal_quarter,
                   COALESCE(et.report_date, make_date(et.fiscal_year, LEAST(12, et.fiscal_quarter * 3), 28)) AS pub_date,
                   left(et.transcript_text, 28000) AS body
            FROM earnings_transcripts et
            WHERE et.fiscal_year >= %s
              AND NOT EXISTS (
                  SELECT 1 FROM document_embeddings de
                  WHERE de.company_id = et.company_id
                    AND de.source_ref = ('TR-' || et.ticker || '-' || et.fiscal_year || 'Q' || et.fiscal_quarter)
              )
            ORDER BY et.fiscal_year DESC, et.fiscal_quarter DESC
            LIMIT %s
            """,
            (int(min_year), int(limit)),
        ).fetchall()

    chunks_saved = 0
    for r in rows:
        src_ref = f"TR-{r['ticker']}-{r['fiscal_year']}Q{r['fiscal_quarter']}"
        chunks = chunk_filing_text(r["body"] or "", chunk_chars=1800, overlap=200, max_chunks=5)
        if not chunks:
            continue
        batch = [
            (
                r["company_id"],
                "earnings_transcript",
                r["pub_date"],
                src_ref,
                idx,
                ch,
                _vec_literal(embed_text_1536(ch)),
            )
            for idx, ch in enumerate(chunks)
        ]
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO document_embeddings (
                        company_id, doc_type, published_at, source_ref, chunk_index, content, embedding
                    ) VALUES (%s, %s, %s::timestamptz, %s, %s, %s, %s::vector)
                    ON CONFLICT (company_id, source_ref, chunk_index) DO NOTHING
                    """,
                    batch,
                )
            conn.commit()
        chunks_saved += len(batch)
    return chunks_saved
