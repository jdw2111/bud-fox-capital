"""SEC Filing Intelligence: "Lazy Prices" QoQ Diffs, Hybrid pgvector Search & Dilution Radar.

$0 external API cost — runs purely in Python + PostgreSQL/pgvector:
  1. QoQ / YoY filing diffing (`sec_filing_diffs`): measures cosine/Jaccard similarity,
     novelty score (0-100), risk-language delta, and newly added sentences across
     consecutive 10-Q/10-K filings per company.
  2. Hybrid Semantic + Full-Text Search (`document_embeddings`): populates the
     1536-dim pgvector HNSW table using deterministic L2-normalized signed feature
     hashing over unigrams & bigrams, combined with PostgreSQL `ts_rank_cd`.
  3. Biotech & Corporate Dilution Radar (`sec_dilution_filings`): parses S-3,
     S-3ASR, 424B5, S-1, and 8-K Item 2.02 / 3.02 filings for offering size & ATM flags.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections import Counter
from typing import Any

from bfc.db import Database

log = logging.getLogger("bfc.ingest.sec_intelligence")

_WORD_RE = re.compile(r"[a-z]{3,24}")
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
_STOPWORDS = {
    "the", "and", "for", "that", "with", "from", "this", "have", "are", "was", "were",
    "will", "our", "their", "its", "not", "but", "may", "can", "all", "any", "such",
    "other", "than", "into", "been", "has", "had", "which", "would", "could", "should",
    "about", "under", "over", "more", "most", "also", "these", "those", "during", "ended",
    "three", "nine", "months", "year", "years", "million", "billion", "table", "contents",
    "item", "part", "form", "note", "notes", "financial", "statements", "see", "inc",
}

RISK_TERMS = {
    "going concern", "substantial doubt", "material weakness", "litigation",
    "investigation", "subpoena", "default", "covenant", "restatement", "impairment",
    "tariff", "export control", "sanctions", "clinical hold", "complete response letter",
    "crl", "adverse event", "dilution", "at-the-market", "shelf registration",
    "liquidity shortfall", "margin compression", "slowdown", "headwind", "layoff",
    "restructuring", "bankruptcy", "delisting", "cybersecurity incident",
}

DILUTION_TERMS = (
    "at-the-market",
    "atm offering",
    "shelf registration",
    "form s-3",
    "424b5",
    "public offering of common stock",
    "warrants to purchase",
    "equity distribution agreement",
    "sales agreement",
)

_DOLLAR_OFFERING_RE = re.compile(
    r"(?:up\s+to|aggregate\s+(?:offering\s+)?price\s+of|maximum\s+aggregate\s+offering\s+price\s+of|gross\s+proceeds\s+of)\s*"
    r"\$\s*([0-9][0-9,\.]*)\s*(billion|million|thousand)?",
    flags=re.I,
)


def _tokenize(text: str) -> list[str]:
    return [w for w in _WORD_RE.findall((text or "").lower()) if w not in _STOPWORDS]


def _count_risk_hits(text: str) -> int:
    low = (text or "").lower()
    return sum(low.count(term) for term in RISK_TERMS)


def _compute_risk_term_deltas(prev_text: str, new_text: str) -> dict[str, int]:
    """Computes exact term-level count shifts across institutional risk vocabulary."""
    p_low = (prev_text or "").lower()
    n_low = (new_text or "").lower()
    deltas: dict[str, int] = {}
    for term in sorted(RISK_TERMS):
        d = n_low.count(term) - p_low.count(term)
        if d != 0:
            deltas[term] = int(d)
    # Keep top 10 largest absolute shifts for compact, high-signal prompts/UI
    top = sorted(deltas.items(), key=lambda kv: (-abs(kv[1]), kv[0]))[:10]
    return dict(top)


def _extract_novel_sentences(base_text: str, target_text: str, *, max_items: int = 3) -> list[str]:
    """Extracts the highest-signal sentences present in `target_text` that are absent from `base_text`."""
    t_base = set(_tokenize(base_text))
    base_low = (base_text or "").lower()
    scored: list[tuple[float, str]] = []
    seen_prefix: set[str] = set()
    for sent in _SENT_SPLIT_RE.split((target_text or "")[:120_000]):
        s_clean = " ".join(sent.split()).strip()
        if len(s_clean) < 70 or len(s_clean) > 420:
            continue
        low = s_clean.lower()
        key = low[:65]
        if key in seen_prefix or key in base_low:
            continue
        seen_prefix.add(key)
        toks = _tokenize(s_clean)
        if len(toks) < 8:
            continue
        new_tok_ratio = sum(1 for t in toks if t not in t_base) / len(toks)
        risk_bonus = 0.55 if any(rt in low for rt in RISK_TERMS) else 0.0
        sc = new_tok_ratio + risk_bonus
        if sc >= 0.22:
            scored.append((sc, s_clean))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [s for _, s in scored[:max_items]]


def _pair_novelty(prev_text: str, new_text: str) -> float | None:
    """Computes standalone 0-100 section novelty score (returns None if either section is empty)."""
    t_prev = _tokenize(prev_text)
    t_new = _tokenize(new_text)
    if len(t_prev) < 20 or len(t_new) < 20:
        return None
    c_prev = Counter(t_prev)
    c_new = Counter(t_new)
    s_prev = set(c_prev.keys())
    s_new = set(c_new.keys())
    union = len(s_prev | s_new)
    jaccard = len(s_prev & s_new) / union if union else 1.0
    dot = sum(c_prev[k] * c_new[k] for k in (s_prev & s_new))
    norm_p = math.sqrt(sum(v * v for v in c_prev.values()))
    norm_n = math.sqrt(sum(v * v for v in c_new.values()))
    cosine = max(0.0, min(1.0, (dot / (norm_p * norm_n)) if (norm_p > 0 and norm_n > 0) else 1.0))
    return round(((1.0 - cosine) * 0.65 + (1.0 - jaccard) * 0.35) * 100.0, 2)


def _resolve_sections(row: dict[str, Any]) -> dict[str, str]:
    """Returns parsed SEC sections, falling back to on-the-fly extraction from full_text when missing."""
    raw_sec = row.get("sections") or {}
    sec = {k: str(v) for k, v in raw_sec.items() if isinstance(v, str) and len(v.strip()) > 40}
    if not (sec.get("risk_factors") or sec.get("mda")):
        ft = str(row.get("full_text") or "")
        if len(ft) >= 1200:
            try:
                from bfc.ingest.sec_warehouse import extract_filing_sections

                extracted = extract_filing_sections(ft, str(row.get("form_type") or "10-Q"))
                for k, v in (extracted or {}).items():
                    if isinstance(v, str) and len(v.strip()) > 40 and k not in sec:
                        sec[k] = v
            except Exception:  # noqa: BLE001
                pass
    return sec


def compute_structured_filing_diff(prev_row: dict[str, Any], new_row: dict[str, Any]) -> dict[str, Any]:
    """Computes apples-to-apples section-level Risk Factor & MD&A redline diffs across consecutive filings."""
    prev_sec = _resolve_sections(prev_row)
    new_sec = _resolve_sections(new_row)

    prev_rf = prev_sec.get("risk_factors") or ""
    new_rf = new_sec.get("risk_factors") or ""
    prev_mda = "\n".join(x for x in (prev_sec.get("mda"), prev_sec.get("liquidity_debt")) if x)
    new_mda = "\n".join(x for x in (new_sec.get("mda"), new_sec.get("liquidity_debt")) if x)

    # Compare apples-to-apples: only include sections present in BOTH filings when possible
    prev_parts: list[str] = []
    new_parts: list[str] = []
    if prev_rf and new_rf:
        prev_parts.append(prev_rf)
        new_parts.append(new_rf)
    if prev_mda and new_mda:
        prev_parts.append(prev_mda)
        new_parts.append(new_mda)

    if prev_parts and new_parts:
        prev_body = "\n".join(prev_parts)
        new_body = "\n".join(new_parts)
    else:
        prev_body = _select_diff_text({**prev_row, "sections": prev_sec})
        new_body = _select_diff_text({**new_row, "sections": new_sec})

    base = compute_text_diff_metrics(prev_body, new_body)
    rf_nov = _pair_novelty(prev_rf, new_rf)
    mda_nov = _pair_novelty(prev_mda, new_mda)

    rf_added = _extract_novel_sentences(prev_rf, new_rf, max_items=3) if (prev_rf and new_rf) else []
    rf_removed = _extract_novel_sentences(new_rf, prev_rf, max_items=2) if (prev_rf and new_rf) else []
    mda_added = _extract_novel_sentences(prev_mda, new_mda, max_items=3) if (prev_mda and new_mda) else []

    risk_term_deltas = _compute_risk_term_deltas(prev_body, new_body)
    section_diffs = {
        "risk_factors_added": rf_added,
        "risk_factors_removed": rf_removed,
        "mda_added": mda_added,
    }

    # Prefer section-tagged excerpts when available so added_excerpts is never empty on real changes
    combined_excerpts: list[str] = []
    for s in rf_added[:2]:
        combined_excerpts.append(f"[RISK+] {s}")
    for s in mda_added[:2]:
        combined_excerpts.append(f"[MD&A+] {s}")
    if not combined_excerpts:
        combined_excerpts = base["added_excerpts"]

    return {
        **base,
        "added_excerpts": combined_excerpts[:4],
        "risk_factors_novelty": rf_nov,
        "mda_novelty": mda_nov,
        "risk_term_deltas": risk_term_deltas,
        "section_diffs": section_diffs,
    }


def compute_text_diff_metrics(prev_text: str, new_text: str) -> dict[str, Any]:
    """Computes Lazy Prices QoQ similarity, novelty score, risk delta, and novel excerpts."""
    t_prev = _tokenize(prev_text)
    t_new = _tokenize(new_text)

    if not t_prev or not t_new:
        return {
            "jaccard_similarity": 1.0,
            "cosine_similarity": 1.0,
            "novelty_score": 0.0,
            "risk_word_delta": 0,
            "dilution_flag": False,
            "added_excerpts": [],
        }

    c_prev = Counter(t_prev)
    c_new = Counter(t_new)
    s_prev = set(c_prev.keys())
    s_new = set(c_new.keys())
    union = len(s_prev | s_new)
    jaccard = len(s_prev & s_new) / union if union else 1.0

    # Term-frequency cosine similarity
    dot = sum(c_prev[k] * c_new[k] for k in (s_prev & s_new))
    norm_p = math.sqrt(sum(v * v for v in c_prev.values()))
    norm_n = math.sqrt(sum(v * v for v in c_new.values()))
    cosine = (dot / (norm_p * norm_n)) if (norm_p > 0 and norm_n > 0) else 1.0
    cosine = max(0.0, min(1.0, cosine))

    # Novelty blends (1 - cosine) and (1 - jaccard) on a 0-100 scale
    novelty = round(((1.0 - cosine) * 0.65 + (1.0 - jaccard) * 0.35) * 100.0, 2)
    risk_delta = _count_risk_hits(new_text) - _count_risk_hits(prev_text)

    # Extract top newly added sentences (high risk/novel token density, absent in prev_text)
    prev_low = (prev_text or "").lower()
    novel_sents: list[tuple[float, str]] = []
    seen_prefix: set[str] = set()
    for sent in _SENT_SPLIT_RE.split((new_text or "")[:120_000]):
        s_clean = " ".join(sent.split()).strip()
        if len(s_clean) < 75 or len(s_clean) > 420:
            continue
        low = s_clean.lower()
        key = low[:65]
        if key in seen_prefix or key in prev_low:
            continue
        seen_prefix.add(key)
        toks = _tokenize(s_clean)
        if len(toks) < 8:
            continue
        new_tok_ratio = sum(1 for t in toks if t not in s_prev) / len(toks)
        risk_bonus = 0.5 if any(rt in low for rt in RISK_TERMS) else 0.0
        score = new_tok_ratio + risk_bonus
        if score >= 0.25:
            novel_sents.append((score, s_clean))

    novel_sents.sort(key=lambda x: x[0], reverse=True)
    added_excerpts = [s for _, s in novel_sents[:4]]

    new_low = (new_text or "").lower()
    dilution_flag = any(term in new_low and term not in prev_low for term in DILUTION_TERMS)

    return {
        "jaccard_similarity": round(jaccard, 4),
        "cosine_similarity": round(cosine, 4),
        "novelty_score": novelty,
        "risk_word_delta": int(risk_delta),
        "dilution_flag": dilution_flag,
        "added_excerpts": added_excerpts,
    }


def embed_text_1536(text: str, dim: int = 1536) -> list[float]:
    """Deterministic L2-normalized 1536-dim signed feature-hashing vector for pgvector."""
    toks = _tokenize(text)[:900]
    vec = [0.0] * dim
    if not toks:
        return vec

    features: list[str] = list(toks)
    # Include bigrams for financial phrase precision ("margin compression", "clinical hold", etc.)
    for i in range(len(toks) - 1):
        features.append(f"{toks[i]}_{toks[i + 1]}")

    for feat in features:
        h = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % dim
        sign = 1.0 if (h[4] & 1) == 0 else -1.0
        vec[idx] += sign

    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 1e-12:
        inv = 1.0 / norm
        vec = [round(v * inv, 6) for v in vec]
    return vec


def _vec_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


def chunk_filing_text(
    text: str,
    *,
    chunk_chars: int = 1800,
    overlap: int = 200,
    max_chunks: int = 10,
) -> list[str]:
    """Splits a cleaned SEC filing into bounded overlapping chunks for pgvector indexing."""
    cleaned = " ".join((text or "").split()).strip()
    if len(cleaned) < 120:
        return []
    chunks: list[str] = []
    step = max(200, chunk_chars - overlap)
    pos = 0
    while pos < len(cleaned) and len(chunks) < max_chunks:
        piece = cleaned[pos : pos + chunk_chars].strip()
        if len(piece) >= 120:
            chunks.append(piece)
        pos += step
    return chunks


def parse_dilution_metadata(form_type: str, full_text: str) -> dict[str, Any]:
    """Extracts offering dollar size, ATM, shelf, and earnings-8K flags from SEC filing text."""
    ft = (form_type or "").upper()
    head = (full_text or "")[:30_000]
    low = head.lower()

    is_shelf = ft.startswith("S-3") or ft == "S-1" or "shelf registration" in low
    is_atm = (
        "at-the-market" in low
        or "at the market" in low
        or "equity distribution agreement" in low
        or ("sales agreement" in low and ft in ("424B5", "S-3", "S-3ASR", "8-K"))
    )
    is_earnings_8k = ft.startswith("8-K") and (
        "item 2.02" in low or "results of operations and financial condition" in low
    )

    offering_usd: float | None = None
    m = _DOLLAR_OFFERING_RE.search(head)
    if m:
        try:
            raw_num = float(m.group(1).replace(",", ""))
            unit = (m.group(2) or "").lower()
            if unit == "billion":
                raw_num *= 1e9
            elif unit == "million":
                raw_num *= 1e6
            elif unit == "thousand":
                raw_num *= 1e3
            if 100_000 <= raw_num <= 200_000_000_000:
                offering_usd = round(raw_num, 2)
        except ValueError:
            offering_usd = None

    # Concise headline summary
    summary = " ".join(head[:500].split())[:280]
    return {
        "offering_usd": offering_usd,
        "is_atm_program": is_atm,
        "is_shelf_reg": is_shelf,
        "is_earnings_8k": is_earnings_8k,
        "headline_summary": summary,
    }


def _select_diff_text(row: dict[str, Any]) -> str:
    sections = row.get("sections") or {}
    parts: list[str] = []
    for k in ("risk_factors", "mda", "liquidity_debt", "headline_items"):
        if sections.get(k):
            parts.append(str(sections[k]))
    if parts:
        return "\n".join(parts)
    return str(row.get("full_text") or "")[:40_000]


def backfill_missing_filing_sections(db: Database, *, limit: int = 1000) -> dict[str, int]:
    """Parses `risk_factors`, `mda`, `liquidity_debt`, etc. for any 10-K/10-Q/20-F filings missing structured sections."""
    from bfc.ingest.sec_warehouse import extract_filing_sections

    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT id, form_type, sections, full_text
            FROM sec_filings
            WHERE form_type IN ('10-K', '10-Q', '20-F')
              AND full_text IS NOT NULL
              AND char_count >= 1200
              AND NOT (COALESCE(sections, '{}'::jsonb) ? 'mda' OR COALESCE(sections, '{}'::jsonb) ? 'risk_factors')
            ORDER BY filing_date DESC
            LIMIT %s
            """,
            (int(limit),),
        ).fetchall()

    updated = 0
    for r in rows:
        parsed = extract_filing_sections(str(r["full_text"] or ""), str(r["form_type"] or "10-Q"))
        if not parsed:
            continue
        merged = {**(r["sections"] or {}), **parsed}
        with db.connection() as conn:
            conn.execute(
                "UPDATE sec_filings SET sections = %s::jsonb WHERE id = %s",
                (json.dumps(merged), int(r["id"])),
            )
            conn.commit()
        updated += 1
    return {"scanned": len(rows), "sections_backfilled": updated}


def compute_all_sec_diffs(
    db: Database,
    *,
    limit: int = 2000,
    company_ids: list[int] | None = None,
    refresh_structured: bool = False,
    latest_only_per_group: bool = False,
) -> dict[str, int]:
    """Computes structured QoQ/YoY Risk-Factor & MD&A redline diffs across 10-K, 10-Q, and 20-F filings."""
    where_cid = "AND sf.company_id = ANY(%s)" if company_ids else ""
    params: tuple[Any, ...] = (list(company_ids),) if company_ids else ()

    with db.connection() as conn:
        filings = conn.execute(
            f"""
            SELECT sf.id, sf.company_id, sf.form_type, sf.filing_date, sf.sections,
                   left(sf.full_text, 240000) AS full_text
            FROM sec_filings sf
            WHERE sf.form_type IN ('10-K', '10-Q', '20-F')
              {where_cid}
            ORDER BY sf.company_id, sf.form_type, sf.filing_date ASC
            """,
            params,
        ).fetchall()
        if refresh_structured:
            existing = {
                r["new_filing_id"]
                for r in conn.execute(
                    """
                    SELECT new_filing_id FROM sec_filing_diffs
                    WHERE (risk_factors_novelty IS NOT NULL OR mda_novelty IS NOT NULL)
                      AND section_diffs <> '{}'::jsonb
                    """
                ).fetchall()
            }
        else:
            existing = {
                r["new_filing_id"]
                for r in conn.execute("SELECT new_filing_id FROM sec_filing_diffs").fetchall()
            }

    by_group: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for f in filings:
        by_group.setdefault((int(f["company_id"]), str(f["form_type"])), []).append(dict(f))

    saved = 0
    for (cid, ftype), grp in by_group.items():
        if len(grp) < 2:
            continue
        indices = [len(grp) - 1] if latest_only_per_group else list(range(1, len(grp)))
        for i in indices:
            if saved >= limit:
                break
            prev_f = grp[i - 1]
            new_f = grp[i]
            if new_f["id"] in existing:
                continue
            metrics = compute_structured_filing_diff(prev_f, new_f)
            with db.connection() as conn:
                conn.execute(
                    """
                    INSERT INTO sec_filing_diffs (
                        company_id, new_filing_id, prev_filing_id, form_type,
                        new_filing_date, prev_filing_date, jaccard_similarity,
                        cosine_similarity, novelty_score, risk_word_delta,
                        dilution_flag, added_excerpts,
                        risk_factors_novelty, mda_novelty, risk_term_deltas, section_diffs
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s::jsonb,%s::jsonb)
                    ON CONFLICT (new_filing_id) DO UPDATE SET
                        jaccard_similarity = EXCLUDED.jaccard_similarity,
                        cosine_similarity = EXCLUDED.cosine_similarity,
                        novelty_score = EXCLUDED.novelty_score,
                        risk_word_delta = EXCLUDED.risk_word_delta,
                        dilution_flag = EXCLUDED.dilution_flag,
                        added_excerpts = EXCLUDED.added_excerpts,
                        risk_factors_novelty = EXCLUDED.risk_factors_novelty,
                        mda_novelty = EXCLUDED.mda_novelty,
                        risk_term_deltas = EXCLUDED.risk_term_deltas,
                        section_diffs = EXCLUDED.section_diffs
                    """,
                    (
                        cid,
                        new_f["id"],
                        prev_f["id"],
                        ftype,
                        new_f["filing_date"],
                        prev_f["filing_date"],
                        metrics["jaccard_similarity"],
                        metrics["cosine_similarity"],
                        metrics["novelty_score"],
                        metrics["risk_word_delta"],
                        metrics["dilution_flag"],
                        json.dumps(metrics["added_excerpts"]),
                        metrics["risk_factors_novelty"],
                        metrics["mda_novelty"],
                        json.dumps(metrics["risk_term_deltas"]),
                        json.dumps(metrics["section_diffs"]),
                    ),
                )
                conn.commit()
            saved += 1

    return {"diffs_saved": saved, "groups_scanned": len(by_group)}


def index_sec_embeddings(db: Database, *, limit: int = 800, max_chunks_per_filing: int = 6) -> dict[str, int]:
    """Populates `document_embeddings` (pgvector + FTS) for unindexed SEC filings."""
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT sf.id, sf.company_id, sf.form_type, sf.filing_date, sf.accession_number,
                   sf.sections, left(sf.full_text, 24000) AS full_text
            FROM sec_filings sf
            WHERE NOT EXISTS (
                SELECT 1 FROM document_embeddings de
                WHERE de.company_id = sf.company_id AND de.source_ref = sf.accession_number
            )
            ORDER BY sf.filing_date DESC
            LIMIT %s
            """,
            (int(limit),),
        ).fetchall()

    filings_indexed = 0
    chunks_saved = 0
    for r in rows:
        sec_map = r["sections"] or {}
        # Prefer structured institutional sections if present, else full_text head
        text_parts = [
            f"[{k.upper()}] {v}"
            for k, v in sec_map.items()
            if isinstance(v, str) and len(v) > 80
        ]
        body = "\n\n".join(text_parts) if text_parts else (r["full_text"] or "")
        chunks = chunk_filing_text(body, chunk_chars=1800, overlap=200, max_chunks=max_chunks_per_filing)
        if not chunks:
            continue

        batch: list[tuple[Any, ...]] = []
        for idx, ch in enumerate(chunks):
            vec_str = _vec_literal(embed_text_1536(ch))
            batch.append(
                (
                    r["company_id"],
                    f"sec_{r['form_type'].lower()}",
                    r["filing_date"],
                    r["accession_number"],
                    idx,
                    ch,
                    vec_str,
                )
            )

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
        filings_indexed += 1
        chunks_saved += len(batch)

    return {"filings_indexed": filings_indexed, "chunks_saved": chunks_saved}


def scan_dilution_filings(db: Database, *, limit: int = 2000) -> dict[str, int]:
    """Populates `sec_dilution_filings` from S-3/424B5/S-1/8-K filings in `sec_filings`."""
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT sf.id, sf.company_id, sf.form_type, sf.filing_date,
                   left(sf.full_text, 30000) AS full_text
            FROM sec_filings sf
            LEFT JOIN sec_dilution_filings df ON df.filing_id = sf.id
            WHERE df.id IS NULL
              AND sf.form_type IN ('S-3', 'S-3ASR', '424B5', '424B3', 'S-1', '8-K')
            ORDER BY sf.filing_date DESC
            LIMIT %s
            """,
            (int(limit),),
        ).fetchall()

    saved = 0
    for r in rows:
        meta = parse_dilution_metadata(r["form_type"], r["full_text"] or "")
        # Only index 8-Ks if they are earnings releases or mention ATM/shelf dilution
        if r["form_type"] == "8-K" and not (
            meta["is_earnings_8k"] or meta["is_atm_program"] or meta["is_shelf_reg"] or meta["offering_usd"]
        ):
            continue
        with db.connection() as conn:
            conn.execute(
                """
                INSERT INTO sec_dilution_filings (
                    company_id, filing_id, form_type, filing_date, offering_usd,
                    is_atm_program, is_shelf_reg, is_earnings_8k, headline_summary
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (filing_id) DO NOTHING
                """,
                (
                    r["company_id"],
                    r["id"],
                    r["form_type"],
                    r["filing_date"],
                    meta["offering_usd"],
                    meta["is_atm_program"],
                    meta["is_shelf_reg"],
                    meta["is_earnings_8k"],
                    meta["headline_summary"],
                ),
            )
            conn.commit()
        saved += 1

    return {"dilution_or_8k_saved": saved, "scanned": len(rows)}


def hybrid_search_filings(
    db: Database,
    query: str,
    *,
    ticker: str | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Hybrid pgvector cosine similarity + PostgreSQL full-text search across SEC filings."""
    q = (query or "").strip()
    if not q:
        return []
    q_vec = _vec_literal(embed_text_1536(q))
    tkr = ticker.strip().upper() if ticker else None

    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT c.ticker, c.name, c.sector, de.doc_type,
                   de.published_at::date AS filing_date, de.source_ref,
                   left(de.content, 600) AS excerpt,
                   ROUND((1.0 - (de.embedding <=> %s::vector))::numeric, 4)::float8 AS vec_sim,
                   ROUND(ts_rank_cd(to_tsvector('english', de.content), plainto_tsquery('english', %s))::numeric, 4)::float8 AS fts_rank,
                   ROUND(
                       (
                           0.55 * GREATEST(0.0, 1.0 - (de.embedding <=> %s::vector))
                           + 0.45 * LEAST(1.0, ts_rank_cd(to_tsvector('english', de.content), plainto_tsquery('english', %s)) * 4.0)
                       )::numeric,
                       4
                   )::float8 AS hybrid_score
            FROM document_embeddings de
            JOIN companies c ON c.id = de.company_id
            WHERE de.embedding IS NOT NULL
              AND (%s::text IS NULL OR c.ticker = %s)
              AND (
                  to_tsvector('english', de.content) @@ plainto_tsquery('english', %s)
                  OR (1.0 - (de.embedding <=> %s::vector)) >= 0.12
              )
            ORDER BY hybrid_score DESC, de.published_at DESC
            LIMIT %s
            """,
            (q_vec, q, q_vec, q, tkr, tkr, q, q_vec, int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]
