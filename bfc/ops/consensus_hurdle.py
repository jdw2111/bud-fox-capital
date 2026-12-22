"""Expectations Investing: Deterministic Consensus Hurdle Bridge & Industry Bottoms-Up KPIs.

$0 extra vendor/LLM cost — runs purely in Python on our existing Postgres datasets:
  - 10Y GAAP Financials (`company_financials`)
  - 3Y Forward Street Consensus (`evidence_snapshots`, `snapshot_kind='fmp_street_intel'`)
  - Revenue Segments & Geography (`company_revenue_segments`)
  - Latest 10-K/10-Q MD&A (`sec_filings`) & Earnings Call Transcripts (`earnings_transcripts`)

Shifts the `fundamentals` desk from "Is this a good company?" to institutional
Expectations Investing:
  1. Reverse-engineers the exact revenue growth, margin expansion (bps vs TTM & 10Y peak),
     incremental margin (dEBITDA / dRev), and EPS-vs-revenue leverage baked into Street consensus.
  2. Maps the company to one of 9 canonical industry driver archetypes and extracts real
     verbatim unit-economics KPIs disclosed in its own SEC filings and earnings transcripts.
  3. Produces a deterministic `hurdle_difficulty` score (Beatable / Balanced / Demanding / Stretched)
     plus concrete flags — fed to `fundamentals` & `bear_critic` and rendered in Stock Dossier Tab 3.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime
from typing import Any

# ---------------------------------------------------------------------------
# 9 Canonical Industry Bottoms-Up Driver Archetypes
# ---------------------------------------------------------------------------

INDUSTRY_ARCHETYPES: dict[str, dict[str, Any]] = {
    "saas_cloud": {
        "label": "SaaS / Cloud / Software",
        "key_drivers": [
            "ARR / net new ARR",
            "Net Revenue Retention (NRR / DBNR)",
            "RPO / cRPO backlog & billings growth",
            "Seat vs. usage/consumption expansion",
            "Rule of 40 & stock-based comp / FCF margin",
        ],
        "kpi_terms": (
            "arr", "annual recurring revenue", "net retention", "net revenue retention",
            "dollar-based net retention", "dbnr", "nrr", "rpo", "crpo",
            "remaining performance obligation", "billings", "gross retention",
            "subscription revenue", "customers with", "annual contract value", "acv",
            "rule of 40", "consumption", "cloud revenue",
        ),
    },
    "semis_hardware": {
        "label": "Semiconductors & Tech Hardware",
        "key_drivers": [
            "Wafer / unit shipments & ASP mix",
            "AI / data center & hyperscaler CapEx demand",
            "Channel / balance-sheet inventory days",
            "Fab utilization & gross margin cycle",
            "Lead times, backlog & product node ramp",
        ],
        "kpi_terms": (
            "data center", "hyperscaler", "wafer", "utilization", "gross margin",
            "inventory days", "days of inventory", "backlog", "book-to-bill",
            "asp", "average selling price", "node", "packaging", "cowos", "hbm",
            "gpu", "ai revenue", "compute", "networking revenue", "lead time",
            "design win", "foundry", "capex",
        ),
    },
    "retail_consumer": {
        "label": "Retail, Restaurants & Consumer",
        "key_drivers": [
            "Comparable / same-store sales (comps)",
            "Traffic vs. average ticket / pricing",
            "Net new store / unit openings",
            "Inventory turns, markdowns & merchandise margin",
            "E-commerce / digital penetration",
        ],
        "kpi_terms": (
            "comparable sales", "comparable store", "same-store", "comp sales",
            "comps", "traffic", "average ticket", "average check", "store count",
            "new stores", "opened", "unit growth", "merchandise margin",
            "inventory", "shrink", "e-commerce", "digital sales", "loyalty",
            "price/mix", "volume/mix", "organic sales",
        ),
    },
    "banks_financials": {
        "label": "Banks, Insurance & Financials",
        "key_drivers": [
            "Net Interest Income (NII) & Net Interest Margin (NIM)",
            "Loan & deposit growth + deposit beta",
            "Credit quality (net charge-offs, ACL / provisions)",
            "Combined ratio / underwriting margin (insurers)",
            "AUM / net inflows / payment volume & ROTCE",
        ],
        "kpi_terms": (
            "net interest income", "nii", "net interest margin", "nim",
            "loan growth", "average loans", "deposits", "deposit beta",
            "net charge-off", "charge-offs", "provision for credit", "nonperforming",
            "cet1", "rotce", "return on tangible", "combined ratio",
            "net written premium", "aum", "assets under management", "net inflows",
            "payment volume", "tpv", "take rate", "efficiency ratio",
        ),
    },
    "biotech_pharma": {
        "label": "Biotech, Pharma & MedTech",
        "key_drivers": [
            "Prescription (TRx/NRx) & patient volume growth",
            "Commercial launch ramp & formulary access",
            "Net pricing / gross-to-net discounts",
            "Patent expiry / Loss of Exclusivity (LoE) cliffs",
            "Phase 2/3 clinical pipeline & procedure volume",
        ],
        "kpi_terms": (
            "prescriptions", "trx", "nrx", "patients", "launch", "gross-to-net",
            "net price", "procedure volume", "procedures", "patent", "exclusivity",
            "biosimilar", "generic", "phase 3", "phase 2", "fda", "pdufa",
            "enrollment", "pivotal", "commercial sales", "product revenue",
            "market share", "formulary",
        ),
    },
    "energy_materials": {
        "label": "Energy, Metals & Materials",
        "key_drivers": [
            "Production volume (boe/d, mboe/d, tons/lbs)",
            "Realized commodity price vs. benchmark (WTI, Henry Hub, Copper)",
            "Unit cash cost / AISC / breakeven per unit",
            "Maintenance vs. growth CapEx & reserve life",
            "Refining crack spreads & utilization",
        ],
        "kpi_terms": (
            "boe/d", "mboe", "barrels", "production", "realized price",
            "breakeven", "cash cost", "aisc", "all-in sustaining", "crack spread",
            "refining margin", "utilization", "throughput", "shipments",
            "tons", "tonnes", "pounds", "copper", "lithium", "gold", "lng",
            "capital expenditures", "drilling", "rig count", "reserves",
        ),
    },
    "industrials_aero": {
        "label": "Industrials, Aerospace & Transport",
        "key_drivers": [
            "Order intake, backlog & book-to-bill ratio",
            "Price realization vs. organic unit volume",
            "Aftermarket / services high-margin revenue mix",
            "Deliveries, load factor / yield & capacity",
            "Supply chain / labor productivity & incremental margins",
        ],
        "kpi_terms": (
            "backlog", "book-to-bill", "orders", "organic growth", "aftermarket",
            "services revenue", "deliveries", "aircraft", "installed base",
            "price realization", "pricing", "volume", "utilization",
            "load factor", "rasm", "casm", "asm", "tonnage", "yield",
            "operating ratio", "incremental margin", "capacity",
        ),
    },
    "reits_utilities": {
        "label": "REITs, Towers, Data Centers & Utilities",
        "key_drivers": [
            "FFO / AFFO per share growth",
            "Same-property NOI & occupancy rate",
            "Cash re-leasing / renewal spreads",
            "Rate base growth, allowed ROE & load growth",
            "Cost of debt refinancing vs. development cap rate",
        ],
        "kpi_terms": (
            "ffo", "affo", "same-store noi", "same-property noi", "occupancy",
            "leasing spread", "re-leasing", "cash spread", "cap rate",
            "rate base", "allowed roe", "megawatts", "mw", "data center",
            "load growth", "power demand", "weighted average interest",
            "lease expiration", "tenant", "development yield",
        ),
    },
    "general_corporate": {
        "label": "Diversified Corporate / Communications",
        "key_drivers": [
            "Organic volume vs. pricing growth",
            "Subscriber / active user count & ARPU",
            "Segment mix shift toward higher-margin lines",
            "Operating leverage & FCF conversion",
        ],
        "kpi_terms": (
            "arpu", "subscribers", "active users", "dau", "mau", "impressions",
            "ad revenue", "organic growth", "backlog", "churn", "pricing",
            "gross margin", "operating margin", "free cash flow", "bookings",
            "gmv", "gross bookings", "take rate",
        ),
    },
}

_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
_NUM_RE = re.compile(r"(?:\$[0-9]|[0-9]+(?:\.[0-9]+)?\s*(?:%|percent|bps|basis points|billion|million|thousand|x|days|stores|boe|mw|gw|million))", re.I)


def classify_industry_archetype(
    sector: str | None,
    industry: str | None,
    company_name: str | None = None,
) -> str:
    """Maps GICS sector/industry into one of 9 canonical bottoms-up driver archetypes."""
    sec = (sector or "").strip().lower()
    ind = (industry or "").strip().lower()
    nm = (company_name or "").strip().lower()
    blob = f"{sec} {ind} {nm}"

    if any(k in blob for k in ("semiconductor", "chip", "foundry", "hardware", "electronic equipment", "storage", "server", "nvidia", "broadcom", "micron", "taiwan semi")):
        return "semis_hardware"
    if any(k in blob for k in ("software", "saas", "cloud", "cybersecurity", "it services", "application", "infrastructure software", "data platform")):
        return "saas_cloud"
    if any(k in blob for k in ("biotech", "pharma", "drug", "therapeutics", "medical device", "medtech", "life science", "health care", "healthcare", "diagnostics", "oncology")):
        return "biotech_pharma"
    if any(k in blob for k in ("reit", "real estate", "tower", "utilities", "electric utility", "power", "water utility")):
        return "reits_utilities"
    if any(k in blob for k in ("bank", "insurance", "financial", "capital markets", "asset management", "broker", "fintech", "payments", "credit services")):
        return "banks_financials"
    if any(k in blob for k in ("energy", "oil", "gas", "refining", "mining", "metal", "copper", "gold", "steel", "chemical", "materials", "lithium", "uranium")):
        return "energy_materials"
    if any(k in blob for k in ("retail", "restaurant", "apparel", "grocery", "consumer staples", "consumer defensive", "food", "beverage", "household", "homebuilding", "homebuilder", "auto", "hotel", "leisure", "specialty retail", "e-commerce")):
        return "retail_consumer"
    if any(k in blob for k in ("industrial", "aerospace", "defense", "machinery", "electrical", "airline", "rail", "freight", "logistics", "engineering", "construction", "space")):
        return "industrials_aero"
    return "general_corporate"


def extract_industry_kpi_snippets(
    archetype_key: str,
    texts: list[tuple[str, str]],
    *,
    max_items: int = 6,
) -> list[dict[str, str]]:
    """Deterministically extracts verbatim industry-specific numeric KPI disclosures from filings/transcripts.

    `texts` is a list of `(source_label, text_body)` pairs. Returns at most `max_items`
    high-signal sentences containing both an industry KPI keyword and a hard numeric metric.
    """
    spec = INDUSTRY_ARCHETYPES.get(archetype_key, INDUSTRY_ARCHETYPES["general_corporate"])
    terms = spec["kpi_terms"]

    scored: list[tuple[float, str, str, str]] = []
    seen_prefix: set[str] = set()

    for src_label, body in texts:
        if not body:
            continue
        for sent in _SENT_SPLIT_RE.split(body[:75_000]):
            clean = " ".join(sent.split()).strip()
            if len(clean) < 55 or len(clean) > 340:
                continue
            if not _NUM_RE.search(clean):
                continue
            low = clean.lower()
            # Filter out boilerplate legal disclaimers / table-of-contents lines
            if any(bad in low for bad in ("forward-looking statements", "safe harbor", "form 10-k", "pursuant to section", "please refer to our")):
                continue
            matched = [t for t in terms if t in low]
            if not matched:
                continue
            key = low[:60]
            if key in seen_prefix:
                continue
            seen_prefix.add(key)
            # Score by distinct KPI hits + number density + slight preference for transcript/MD&A
            num_hits = len(_NUM_RE.findall(clean))
            sc = len(matched) * 1.6 + min(3, num_hits) * 0.6 + (0.4 if "Call" in src_label else 0.0)
            scored.append((sc, src_label, matched[0], clean))

    scored.sort(key=lambda x: x[0], reverse=True)
    out: list[dict[str, str]] = []
    used_terms: dict[str, int] = {}
    for _, src_label, kpi_term, sent in scored:
        # Avoid repeating the exact same KPI keyword 5 times so we get broad driver coverage
        if used_terms.get(kpi_term, 0) >= 2 and len(scored) > max_items:
            continue
        used_terms[kpi_term] = used_terms.get(kpi_term, 0) + 1
        out.append({"source": src_label, "driver": kpi_term, "quote": sent})
        if len(out) >= max_items:
            break
    return out


def _f(v: Any) -> float | None:
    if v is None:
        return None
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _parse_date(v: Any) -> date | None:
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, str) and len(v) >= 10:
        try:
            return date.fromisoformat(v[:10])
        except ValueError:
            return None
    return None


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    return round((s[mid - 1] + s[mid]) / 2.0, 2) if n % 2 == 0 else round(s[mid], 2)


def compute_consensus_hurdle_bridge(
    *,
    ticker: str,
    sector: str | None,
    industry: str | None,
    company_name: str | None = None,
    fy_rows: list[dict[str, Any]],
    forward_estimates: list[dict[str, Any]],
    segments: list[dict[str, Any]] | None = None,
    kpi_snippets: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Computes the deterministic Expectations / Consensus Hurdle Bridge.

    `fy_rows` should be annual (FY / 10-K) financial rows sorted ascending by `period_end`.
    `forward_estimates` should be sorted ascending by `fiscal_end` with `rev_avg`, `ebitda_avg`, `eps_avg`.
    """
    arch_key = classify_industry_archetype(sector, industry, company_name)
    arch = INDUSTRY_ARCHETYPES[arch_key]

    # Normalize & sort annual GAAP history ascending
    clean_fy = [
        r for r in (fy_rows or [])
        if _f(r.get("revenue_usd")) is not None and (_f(r.get("revenue_usd")) or 0) > 0
    ]
    clean_fy.sort(key=lambda r: str(r.get("period_end") or ""))

    last_fy = clean_fy[-1] if clean_fy else None
    last_fy_date = _parse_date(last_fy.get("period_end")) if last_fy else None
    last_fy_rev = _f(last_fy.get("revenue_usd")) if last_fy else None
    last_fy_opinc = _f(last_fy.get("operating_income_usd")) if last_fy else None
    last_fy_netinc = _f(last_fy.get("net_income_usd")) if last_fy else None
    last_fy_eps = _f(last_fy.get("eps_diluted")) if last_fy else None
    last_fy_fcf = _f(last_fy.get("free_cash_flow_usd")) if last_fy else None

    # Historical revenue growth, margin history, and incremental operating margin
    hist_op_margins: list[float] = []
    hist_inc_op_margins: list[float] = []
    hist_yoy_rev_growths: list[float] = []

    for i, r in enumerate(clean_fy):
        rev = _f(r.get("revenue_usd"))
        op = _f(r.get("operating_income_usd"))
        if rev and rev > 0 and op is not None:
            hist_op_margins.append(round(100.0 * op / rev, 2))
        if i > 0:
            prev_rev = _f(clean_fy[i - 1].get("revenue_usd"))
            prev_op = _f(clean_fy[i - 1].get("operating_income_usd"))
            if prev_rev and prev_rev > 0 and rev and rev > 0:
                g = (rev / prev_rev - 1.0) * 100.0
                if -90.0 <= g <= 500.0:
                    hist_yoy_rev_growths.append(round(g, 2))
                d_rev = rev - prev_rev
                if op is not None and prev_op is not None and abs(d_rev) >= 0.03 * prev_rev:
                    inc_m = 100.0 * (op - prev_op) / d_rev
                    if -100.0 <= inc_m <= 150.0:
                        hist_inc_op_margins.append(round(inc_m, 2))

    hist_3y_cagr: float | None = None
    if len(clean_fy) >= 4:
        r_old = _f(clean_fy[-4].get("revenue_usd"))
        if r_old and r_old > 0 and last_fy_rev and last_fy_rev > 0:
            hist_3y_cagr = round(((last_fy_rev / r_old) ** (1.0 / 3.0) - 1.0) * 100.0, 2)
    elif len(clean_fy) >= 2:
        r_old = _f(clean_fy[0].get("revenue_usd"))
        yrs = max(1, len(clean_fy) - 1)
        if r_old and r_old > 0 and last_fy_rev and last_fy_rev > 0:
            hist_3y_cagr = round(((last_fy_rev / r_old) ** (1.0 / yrs) - 1.0) * 100.0, 2)

    recent_yoy_rev = hist_yoy_rev_growths[-1] if hist_yoy_rev_growths else None
    last_op_margin = round(100.0 * last_fy_opinc / last_fy_rev, 2) if (last_fy_rev and last_fy_opinc is not None) else None
    last_net_margin = round(100.0 * last_fy_netinc / last_fy_rev, 2) if (last_fy_rev and last_fy_netinc is not None) else None
    last_fcf_margin = round(100.0 * last_fy_fcf / last_fy_rev, 2) if (last_fy_rev and last_fy_fcf is not None) else None
    peak_10y_op_margin = round(max(hist_op_margins[-10:]), 2) if hist_op_margins else None
    median_5y_op_margin = _median(hist_op_margins[-5:]) if hist_op_margins else None
    median_hist_inc_margin = _median(hist_inc_op_margins[-6:]) if hist_inc_op_margins else None

    # Share count 3Y CAGR (detect buyback reliance vs dilution)
    share_cagr_3y: float | None = None
    sh_vals = [_f(r.get("shares_diluted")) for r in clean_fy[-4:]]
    sh_vals_ok = [s for s in sh_vals if s and s > 0]
    if len(sh_vals_ok) >= 2:
        yrs = len(sh_vals_ok) - 1
        share_cagr_3y = round(((sh_vals_ok[-1] / sh_vals_ok[0]) ** (1.0 / yrs) - 1.0) * 100.0, 2)

    # Filter & sort forward consensus estimates strictly after last_fy_date (when known)
    fwd_clean: list[dict[str, Any]] = []
    for fe in (forward_estimates or []):
        rev_a = _f(fe.get("rev_avg"))
        if rev_a is None or rev_a <= 0:
            continue
        fd = _parse_date(fe.get("fiscal_end"))
        if last_fy_date and fd and fd <= last_fy_date:
            continue
        eb_a = _f(fe.get("ebitda_avg"))
        eps_a = _f(fe.get("eps_avg"))
        eb_m = round(100.0 * eb_a / rev_a, 2) if (eb_a is not None and rev_a > 0) else None
        fwd_clean.append(
            {
                "fiscal_end": str(fe.get("fiscal_end") or "")[:10],
                "fiscal_date": fd,
                "rev_avg": rev_a,
                "ebitda_avg": eb_a,
                "ebitda_margin_pct": eb_m,
                "eps_avg": eps_a,
                "num_analysts": int(fe.get("num_analysts_eps") or 0),
            }
        )
    fwd_clean.sort(key=lambda x: x["fiscal_end"])

    fy1 = fwd_clean[0] if len(fwd_clean) >= 1 else None
    fy2 = fwd_clean[1] if len(fwd_clean) >= 2 else None
    fy3 = fwd_clean[2] if len(fwd_clean) >= 3 else None

    # Annualized revenue CAGR from last_fy to FY+1 (handles 1Y or 2Y gap cleanly!)
    fy1_ann_rev_growth: float | None = None
    if last_fy_rev and last_fy_rev > 0 and fy1:
        gap_yrs = 1.0
        if last_fy_date and fy1["fiscal_date"]:
            gap_yrs = max(0.75, round((fy1["fiscal_date"] - last_fy_date).days / 365.25, 2))
        fy1_ann_rev_growth = round(((fy1["rev_avg"] / last_fy_rev) ** (1.0 / gap_yrs) - 1.0) * 100.0, 2)

    fy2_rev_growth: float | None = None
    if fy1 and fy2 and fy1["rev_avg"] > 0:
        fy2_rev_growth = round((fy2["rev_avg"] / fy1["rev_avg"] - 1.0) * 100.0, 2)

    fwd_rev_cagr: float | None = None
    if fy1_ann_rev_growth is not None and fy2_rev_growth is not None:
        fwd_rev_cagr = round(0.5 * (fy1_ann_rev_growth + fy2_rev_growth), 2)
    elif fy2_rev_growth is not None:
        fwd_rev_cagr = fy2_rev_growth
    elif fy1_ann_rev_growth is not None:
        fwd_rev_cagr = fy1_ann_rev_growth

    # Implied EBITDA margin shift (FY+1 -> FY+2) and incremental EBITDA margin
    margin_shift_fy1_to_fy2_bps: int | None = None
    implied_inc_ebitda_margin: float | None = None
    if fy1 and fy2 and fy1["ebitda_margin_pct"] is not None and fy2["ebitda_margin_pct"] is not None:
        margin_shift_fy1_to_fy2_bps = int(round((fy2["ebitda_margin_pct"] - fy1["ebitda_margin_pct"]) * 100.0))
        d_rev = fy2["rev_avg"] - fy1["rev_avg"]
        if fy1["ebitda_avg"] is not None and fy2["ebitda_avg"] is not None and abs(d_rev) >= 0.02 * fy1["rev_avg"]:
            inc = 100.0 * (fy2["ebitda_avg"] - fy1["ebitda_avg"]) / d_rev
            if -100.0 <= inc <= 200.0:
                implied_inc_ebitda_margin = round(inc, 1)

    # EPS growth vs Revenue growth (FY+1 -> FY+2) to detect margin/buyback leverage
    fy2_eps_growth: float | None = None
    eps_minus_rev_leverage: float | None = None
    if fy1 and fy2 and fy1["eps_avg"] is not None and fy2["eps_avg"] is not None and fy1["eps_avg"] > 0.05:
        fy2_eps_growth = round((fy2["eps_avg"] / fy1["eps_avg"] - 1.0) * 100.0, 2)
        if fy2_rev_growth is not None:
            eps_minus_rev_leverage = round(fy2_eps_growth - fy2_rev_growth, 2)

    # Segment mix bridge (if product/geo segments exist)
    seg_bridge: dict[str, Any] | None = None
    prod_seg = next((s for s in (segments or []) if s.get("segment_type") == "product"), None)
    geo_seg = next((s for s in (segments or []) if s.get("segment_type") == "geographic"), None)
    if prod_seg or geo_seg:
        top_name = prod_seg.get("top_segment_name") if prod_seg else None
        top_pct = _f(prod_seg.get("top_segment_pct")) if prod_seg else None
        implied_rest_growth: float | None = None
        if top_pct is not None and 25.0 <= top_pct <= 85.0 and fwd_rev_cagr is not None and fwd_rev_cagr > 2.0:
            # Sensitivity: if top segment slows to half of consolidated target, what must remaining segments grow?
            w_top = top_pct / 100.0
            slow_top = fwd_rev_cagr * 0.5
            implied_rest_growth = round((fwd_rev_cagr - w_top * slow_top) / max(0.10, 1.0 - w_top), 1)
        seg_bridge = {
            "top_product_segment": top_name,
            "top_product_pct": round(top_pct, 1) if top_pct is not None else None,
            "us_pct": round(_f(geo_seg.get("us_pct")), 1) if (geo_seg and _f(geo_seg.get("us_pct")) is not None) else None,
            "china_pct": round(_f(geo_seg.get("china_pct")), 1) if (geo_seg and _f(geo_seg.get("china_pct")) is not None) else None,
            "rest_growth_if_top_halves_pct": implied_rest_growth,
        }

    # Deterministic Hurdle Difficulty Scoring (0=very conservative/beatable .. 100=stretched hockey-stick)
    hurdle_score = 45.0
    flags: list[str] = []

    if fwd_rev_cagr is not None and hist_3y_cagr is not None:
        accel = fwd_rev_cagr - hist_3y_cagr
        if accel >= 8.0:
            hurdle_score += 22.0
            flags.append(f"Consensus requires +{accel:.1f}pp revenue acceleration ({fwd_rev_cagr:+.1f}% fwd vs {hist_3y_cagr:+.1f}% 3Y CAGR)")
        elif accel >= 3.5:
            hurdle_score += 11.0
            flags.append(f"Consensus assumes moderate acceleration (+{accel:.1f}pp vs 3Y CAGR)")
        elif accel <= -6.0:
            hurdle_score -= 14.0
            flags.append(f"Consensus bakes in sharp deceleration ({fwd_rev_cagr:+.1f}% fwd vs {hist_3y_cagr:+.1f}% 3Y CAGR — lower bar)")
        elif accel <= -2.5:
            hurdle_score -= 7.0
            flags.append(f"Consensus models deceleration ({accel:.1f}pp below 3Y CAGR)")

    if fwd_rev_cagr is not None and recent_yoy_rev is not None:
        vs_recent = fwd_rev_cagr - recent_yoy_rev
        if vs_recent >= 7.0:
            hurdle_score += 12.0
            flags.append(f"Fwd revenue ({fwd_rev_cagr:+.1f}%) must re-accelerate +{vs_recent:.1f}pp above latest FY ({recent_yoy_rev:+.1f}%)")
        elif vs_recent <= -7.0:
            hurdle_score -= 8.0

    if margin_shift_fy1_to_fy2_bps is not None:
        if margin_shift_fy1_to_fy2_bps >= 250:
            hurdle_score += 18.0
            flags.append(f"Consensus requires +{margin_shift_fy1_to_fy2_bps} bps EBITDA margin expansion (FY+1→FY+2)")
        elif margin_shift_fy1_to_fy2_bps >= 120:
            hurdle_score += 9.0
            flags.append(f"Consensus embeds +{margin_shift_fy1_to_fy2_bps} bps EBITDA margin expansion (FY+1→FY+2)")
        elif margin_shift_fy1_to_fy2_bps <= -50:
            hurdle_score -= 8.0
            flags.append(f"Consensus already assumes {margin_shift_fy1_to_fy2_bps} bps EBITDA margin compression")

    if implied_inc_ebitda_margin is not None:
        if implied_inc_ebitda_margin >= 75.0 and arch_key != "saas_cloud":
            hurdle_score += 15.0
            flags.append(f"Stretched implied incremental EBITDA margin ({implied_inc_ebitda_margin:.0f}% of new revenue dropping to EBITDA)")
        elif median_hist_inc_margin is not None and (implied_inc_ebitda_margin - median_hist_inc_margin) >= 22.0:
            hurdle_score += 11.0
            flags.append(
                f"Implied incremental margin ({implied_inc_ebitda_margin:.0f}%) exceeds historical incremental operating margin ({median_hist_inc_margin:.0f}%)"
            )

    if eps_minus_rev_leverage is not None:
        if eps_minus_rev_leverage >= 15.0:
            hurdle_score += 10.0
            flags.append(f"Heavy EPS leverage: FY+2 EPS ({fy2_eps_growth:+.1f}%) must outpace revenue ({fy2_rev_growth:+.1f}%) by +{eps_minus_rev_leverage:.1f}pp")
        elif eps_minus_rev_leverage <= -3.0:
            hurdle_score -= 5.0

    if not fwd_clean:
        hurdle_label = "No Street Consensus"
        hurdle_score_out = None
    else:
        hurdle_score_out = round(max(0.0, min(100.0, hurdle_score)), 1)
        if hurdle_score_out >= 74.0:
            hurdle_label = "Stretched / Hockey-Stick"
        elif hurdle_score_out >= 56.0:
            hurdle_label = "Demanding"
        elif hurdle_score_out >= 36.0:
            hurdle_label = "Balanced / Achievable"
        else:
            hurdle_label = "Conservative / Beatable"

    return {
        "ticker": ticker,
        "industry_archetype": arch_key,
        "industry_archetype_label": arch["label"],
        "key_bottoms_up_drivers": arch["key_drivers"],
        "hurdle_realism": hurdle_label,
        "hurdle_difficulty_score": hurdle_score_out,
        "hurdle_flags": flags,
        "historical_baseline": {
            "last_fy_end": str(last_fy_date) if last_fy_date else None,
            "last_fy_rev_usd": last_fy_rev,
            "last_fy_op_margin_pct": last_op_margin,
            "last_fy_net_margin_pct": last_net_margin,
            "last_fy_fcf_margin_pct": last_fcf_margin,
            "hist_3y_rev_cagr_pct": hist_3y_cagr,
            "recent_yoy_rev_growth_pct": recent_yoy_rev,
            "median_5y_op_margin_pct": median_5y_op_margin,
            "peak_10y_op_margin_pct": peak_10y_op_margin,
            "median_hist_incremental_op_margin_pct": median_hist_inc_margin,
            "share_count_3y_cagr_pct": share_cagr_3y,
        },
        "consensus_hurdles": {
            "fy1_end": fy1["fiscal_end"] if fy1 else None,
            "fy1_rev_usd": fy1["rev_avg"] if fy1 else None,
            "fy1_ann_rev_growth_pct": fy1_ann_rev_growth,
            "fy1_ebitda_margin_pct": fy1["ebitda_margin_pct"] if fy1 else None,
            "fy1_eps": fy1["eps_avg"] if fy1 else None,
            "fy2_end": fy2["fiscal_end"] if fy2 else None,
            "fy2_rev_usd": fy2["rev_avg"] if fy2 else None,
            "fy2_rev_growth_pct": fy2_rev_growth,
            "fy2_ebitda_margin_pct": fy2["ebitda_margin_pct"] if fy2 else None,
            "fy2_eps": fy2["eps_avg"] if fy2 else None,
            "fy2_eps_growth_pct": fy2_eps_growth,
            "fwd_2y_rev_cagr_pct": fwd_rev_cagr,
            "margin_shift_fy1_to_fy2_bps": margin_shift_fy1_to_fy2_bps,
            "implied_incremental_ebitda_margin_pct": implied_inc_ebitda_margin,
            "eps_minus_rev_leverage_pp": eps_minus_rev_leverage,
            "analyst_count": fy1["num_analysts"] if fy1 else 0,
            "fy3_end": fy3["fiscal_end"] if fy3 else None,
            "fy3_rev_usd": fy3["rev_avg"] if fy3 else None,
        },
        "segment_mix_check": seg_bridge,
        "extracted_bottoms_up_kpis": kpi_snippets or [],
    }


def build_company_consensus_hurdle(conn, company_id: int) -> dict[str, Any] | None:
    """Loads real GAAP history, 3Y forward consensus, segments, and MD&A/transcript KPIs for one company."""
    comp = conn.execute(
        "SELECT id, ticker, name, sector, industry, is_etf FROM companies WHERE id = %s",
        (int(company_id),),
    ).fetchone()
    if not comp or comp.get("is_etf") or str(comp.get("sector") or "") == "Crypto":
        return None

    fy_rows = conn.execute(
        """
        SELECT period_end, revenue_usd::float8 AS revenue_usd,
               gross_profit_usd::float8 AS gross_profit_usd,
               operating_income_usd::float8 AS operating_income_usd,
               net_income_usd::float8 AS net_income_usd,
               eps_diluted::float8 AS eps_diluted,
               free_cash_flow_usd::float8 AS free_cash_flow_usd,
               shares_diluted::float8 AS shares_diluted
        FROM company_financials
        WHERE company_id = %s
          AND (fiscal_period = 'FY' OR form_type IN ('10-K', '20-F'))
          AND revenue_usd IS NOT NULL
        ORDER BY period_end ASC
        """,
        (int(company_id),),
    ).fetchall()
    # Deduplicate by fiscal year (keep latest filing per period_end year)
    fy_by_yr: dict[int, dict[str, Any]] = {}
    for r in fy_rows:
        d = _parse_date(r.get("period_end"))
        if d:
            fy_by_yr[d.year] = dict(r)
    fy_clean = [fy_by_yr[y] for y in sorted(fy_by_yr.keys())]

    # Primary forward consensus source: `analyst_estimates_history` (full 900+ equity coverage),
    # merged with latest `fmp_street_intel` snapshot entries so every company gets FY+1/FY+2/FY+3 estimates!
    fwd_by_end: dict[str, dict[str, Any]] = {}
    try:
        est_rows = conn.execute(
            """
            SELECT fiscal_date, rev_avg::float8 AS rev_avg,
                   ebitda_avg::float8 AS ebitda_avg,
                   eps_avg::float8 AS eps_avg,
                   num_analysts_eps
            FROM analyst_estimates_history
            WHERE company_id = %s
              AND rev_avg IS NOT NULL AND rev_avg > 0
              AND fiscal_date >= CURRENT_DATE - INTERVAL '60 days'
            ORDER BY fiscal_date ASC
            LIMIT 6
            """,
            (int(company_id),),
        ).fetchall()
        for er in est_rows:
            k = str(er["fiscal_date"])[:10]
            fwd_by_end[k] = {
                "fiscal_end": k,
                "rev_avg": er["rev_avg"],
                "ebitda_avg": er["ebitda_avg"],
                "eps_avg": er["eps_avg"],
                "num_analysts_eps": er["num_analysts_eps"] or 0,
            }
    except Exception:  # noqa: BLE001
        pass

    fmp_row = conn.execute(
        """
        SELECT payload
        FROM evidence_snapshots
        WHERE company_id = %s AND snapshot_kind = 'fmp_street_intel'
        ORDER BY as_of_ts DESC
        LIMIT 1
        """,
        (int(company_id),),
    ).fetchone()
    for fe in ((fmp_row or {}).get("payload") or {}).get("forward_estimates") or []:
        k = str(fe.get("fiscal_end") or "")[:10]
        if k and k not in fwd_by_end:
            fwd_by_end[k] = dict(fe)
    fwd_est = [fwd_by_end[k] for k in sorted(fwd_by_end.keys())]

    seg_rows = []
    try:
        seg_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT DISTINCT ON (segment_type)
                       segment_type, top_segment_name,
                       top_segment_pct::float8 AS top_segment_pct,
                       us_pct::float8 AS us_pct,
                       china_pct::float8 AS china_pct
                FROM company_revenue_segments
                WHERE company_id = %s
                ORDER BY segment_type, period_date DESC
                """,
                (int(company_id),),
            ).fetchall()
        ]
    except Exception:  # noqa: BLE001
        seg_rows = []

    arch_key = classify_industry_archetype(comp.get("sector"), comp.get("industry"), comp.get("name"))
    texts: list[tuple[str, str]] = []
    try:
        tr_rows = conn.execute(
            """
            SELECT fiscal_year, fiscal_quarter, left(transcript_text, 45000) AS body
            FROM earnings_transcripts
            WHERE company_id = %s
            ORDER BY fiscal_year DESC, fiscal_quarter DESC
            LIMIT 2
            """,
            (int(company_id),),
        ).fetchall()
        for t in tr_rows:
            texts.append((f"Q{t['fiscal_quarter']} {t['fiscal_year']} Call", str(t["body"] or "")))
    except Exception:  # noqa: BLE001
        pass

    try:
        fl_rows = conn.execute(
            """
            SELECT form_type, filing_date, sections->>'mda' AS mda
            FROM sec_filings
            WHERE company_id = %s AND form_type IN ('10-Q', '10-K', '20-F')
              AND sections ? 'mda'
            ORDER BY filing_date DESC
            LIMIT 2
            """,
            (int(company_id),),
        ).fetchall()
        for fl in fl_rows:
            texts.append((f"{fl['form_type']} MD&A ({fl['filing_date']})", str(fl["mda"] or "")))
    except Exception:  # noqa: BLE001
        pass

    kpis = extract_industry_kpi_snippets(arch_key, texts, max_items=6)
    return compute_consensus_hurdle_bridge(
        ticker=str(comp["ticker"]),
        sector=comp.get("sector"),
        industry=comp.get("industry"),
        company_name=comp.get("name"),
        fy_rows=fy_clean,
        forward_estimates=fwd_est,
        segments=seg_rows,
        kpi_snippets=kpis,
    )
