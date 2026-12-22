"""Anti-hallucination fact provenance verifier & prompt-injection framing.

Inspired by ARTEX's nonce-tagged untrusted-output boundary and fact-provenance
anti-echo verification:
  1. Every external data payload (SEC filings, news, transcripts, API JSON) is
     wrapped in a per-run nonce boundary so LLMs treat it strictly as data.
  2. Every evidence quote submitted by a specialist desk must match verbatim
     against recorded tool outputs from the same run AND must NOT simply echo
     text the agent itself typed in an earlier tool input.
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

MIN_SUBSTRING_LEN = 12
SUBSTANTIVE_QUOTE_LEN = 30
MIN_STRUCTURED_KV_LEN = 18
MAX_EVIDENCE_LINES = 20
_HAS_DIGIT_RE = re.compile(r"\d")


def wrap_untrusted_data(label: str, text: str, nonce: str | None = None) -> tuple[str, str]:
    """Frames untrusted external text (filings/news/APIs) inside a per-run nonce tag."""
    tok = nonce or secrets.token_hex(8)
    wrapped = (
        f"<<<UNTRUSTED_DATA:{label}:{tok}>>>\n"
        f"{text}\n"
        f"<<<END_UNTRUSTED_DATA:{label}:{tok}>>>"
    )
    return wrapped, tok


@dataclass(frozen=True)
class ProvenanceCheckResult:
    verified: bool
    reason: str
    matched_quotes: int
    total_quotes: int


_UNICODE_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    # JSON-escaped typography -> canonical ASCII/UTF-8
    ("\\u2014", "-"),
    ("\\u2013", "-"),
    ("\\u2012", "-"),
    ("\\u2015", "-"),
    ("\\u2212", "-"),
    ("\\u2019", "'"),
    ("\\u2018", "'"),
    ("\\u02bc", "'"),
    ("\\u201c", '"'),
    ("\\u201d", '"'),
    ("\\u00b7", "·"),
    ("\\u2022", "·"),
    ("\\u2026", "..."),
    ("\\u00a0", " "),
    ("\\u0026", "&"),
    ('\\"', '"'),
    # Literal Unicode typography -> same canonical targets (symmetric!)
    ("\u2014", "-"),
    ("\u2013", "-"),
    ("\u2012", "-"),
    ("\u2015", "-"),
    ("\u2212", "-"),
    ("\x14", "-"),  # occasional LLM control-char decode of \u2014
    ("\u2019", "'"),
    ("\u2018", "'"),
    ("\u02bc", "'"),
    ("\u201c", '"'),
    ("\u201d", '"'),
    ("\u2022", "·"),
    ("\u2026", "..."),
    ("\u00a0", " "),
)


def _normalize_unicode_escapes(text: str) -> str:
    """Symmetrically normalizes JSON-escaped and literal Unicode typography on both quote and output."""
    out = text
    for src, dst in _UNICODE_REPLACEMENTS:
        if src in out:
            out = out.replace(src, dst)
    return out


_WS_RE = re.compile(r"\s+")


def _collapse_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


_JSON_KV_SPLIT_RE = re.compile(r',\s*(?="[A-Za-z0-9_]+":)')
_UNQUOTED_KV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):\s*(.*)$")
_UNQUOTED_STRUCTURED_KV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]+):\s*(.+)$")
_UNQUOTED_MULTI_KV_SPLIT_RE = re.compile(r",\s*(?=[A-Za-z_][A-Za-z0-9_]*:\s*)")
_STRUCTURED_JSON_KV_RE = re.compile(r'^"?([A-Za-z_][A-Za-z0-9_]{3,})":\s*(.+)$')
_MISSING_LEADING_QUOTE_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)":\s*')
_JS_UNQUOTED_KEY_RE = re.compile(r'([{\[,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)')


def _to_exact_decimal(val: Any) -> Decimal | None:
    """Parses ints/floats/numeric strings into exact Decimal; rejects bools and non-numbers."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        try:
            return Decimal(str(val))
        except InvalidOperation:
            return None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return Decimal(s)
        except InvalidOperation:
            return None
    return None


def _extract_json_objects(text: str) -> list[Any]:
    """Extracts top-level JSON objects/arrays embedded inside recorded tool outputs."""
    decoder = json.JSONDecoder()
    objs: list[Any] = []
    idx = 0
    n = len(text)
    while idx < n:
        brace = text.find("{", idx)
        bracket = text.find("[", idx)
        if brace == -1 and bracket == -1:
            break
        if brace == -1:
            pos = bracket
        elif bracket == -1:
            pos = brace
        else:
            pos = min(brace, bracket)
        try:
            obj, end = decoder.raw_decode(text, pos)
            if isinstance(obj, (dict, list)):
                objs.append(obj)
            idx = max(end, pos + 1)
        except ValueError:
            idx = pos + 1
    return objs


def _iter_dicts(obj: Any):
    """Yields every dict recursively contained inside a JSON object/array."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            if isinstance(v, (dict, list)):
                yield from _iter_dicts(v)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                yield from _iter_dicts(item)


def _json_values_equal(qv: Any, pv: Any) -> bool:
    """Strict, zero-hallucination JSON value equality (exact Decimal for numeric/string-numeric, symmetric typography)."""
    if qv is None or pv is None:
        return qv is pv
    if isinstance(qv, bool) or isinstance(pv, bool):
        return isinstance(qv, bool) and isinstance(pv, bool) and (qv is pv)
    if isinstance(qv, dict):
        return isinstance(pv, dict) and _dict_is_subset(qv, pv)
    if isinstance(qv, list):
        if not isinstance(pv, list) or not qv:
            return False
        return all(any(_json_values_equal(qi, pi) for pi in pv) for qi in qv)

    # Exact numeric comparison (handles PG NUMERIC serialized as "249643000000.00" vs 249643000000.0)
    qd = _to_exact_decimal(qv)
    pd = _to_exact_decimal(pv)
    if qd is not None and pd is not None:
        return qd == pd

    if isinstance(qv, str) and isinstance(pv, str):
        nq = _collapse_ws(_normalize_unicode_escapes(qv))
        np = _collapse_ws(_normalize_unicode_escapes(pv))
        if nq == np:
            return True
        # Allow verbatim substring match on long prose fields inside JSON (e.g., filing/transcript excerpts)
        if len(nq) >= SUBSTANTIVE_QUOTE_LEN and nq in np:
            return True
        return False

    return qv == pv


def _dict_is_subset(qdict: dict[str, Any], pdict: dict[str, Any]) -> bool:
    if not qdict:
        return False
    for k, qv in qdict.items():
        if k not in pdict:
            return False
        if not _json_values_equal(qv, pdict[k]):
            return False
    return True


def _dict_has_substantive_content(d: dict[str, Any], raw_quote: str) -> bool:
    """Prevents trivial 1-key dicts like {'a': 1} unless key/value meets substantiveness criteria."""
    if len(raw_quote) >= SUBSTANTIVE_QUOTE_LEN:
        return True
    if len(raw_quote) >= MIN_SUBSTRING_LEN and _HAS_DIGIT_RE.search(raw_quote):
        return True
    # Structured boolean/null/enum JSON KV pair (e.g. "guidance_raised_flag": false, "refi_tier": "manageable")
    if len(raw_quote) >= MIN_STRUCTURED_KV_LEN and any(len(str(k)) >= 4 for k in d.keys()):
        return True
    return False


def _try_parse_json_dict(q: str) -> dict[str, Any] | None:
    """Attempts to parse a quote or fragment (`"k": v, ...`) as a strict JSON dict."""
    s = q.strip().rstrip(",").strip()
    if not s:
        return None
    if _MISSING_LEADING_QUOTE_RE.match(s):
        s = '"' + s
    candidates = [s]
    if not (s.startswith("{") and s.endswith("}")):
        candidates.append("{" + s + "}")
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict) and parsed:
                return parsed
        except ValueError:
            continue
    return None


def _json_dict_matches_packet(qdict: dict[str, Any], all_packet_dicts: list[dict[str, Any]]) -> bool:
    """Checks whether `qdict` is a verified subset of a packet dict, or (if >=2 top-level keys)
    every individual `{k: v}` pair is a verified subset of a packet dict."""
    if not all_packet_dicts:
        return False
    if any(_dict_is_subset(qdict, pd) for pd in all_packet_dicts):
        return True
    # Allow cross-section flat KV bundles (`"adv_usd_20d": 123, "short_ratio_days_to_cover": 0.95`)
    # ONLY when every single key-value entry matches a packet dict verbatim (nested values stay bound to their key!)
    if len(qdict) >= 2:
        return all(
            any(_dict_is_subset({k: v}, pd) for pd in all_packet_dicts)
            for k, v in qdict.items()
        )
    return False


def _parse_embedded_json_value(raw_v: str) -> Any | None:
    """Parses JSON (or JS-object unquoted-key) values like `[{...}]` or `{consensus: 210.6}`."""
    s = raw_v.strip()
    if not s or s[0] not in "{[":
        return None
    for cand in (s, _JS_UNQUOTED_KEY_RE.sub(r'\1"\2"\3', s)):
        try:
            return json.loads(cand)
        except ValueError:
            continue
    return None


def _unquoted_kv_matches(k: str, raw_v: str, norm_out: str, all_packet_dicts: list[dict[str, Any]]) -> bool:
    raw_s = raw_v.strip()
    v = raw_s.strip('"').strip("'")
    if raw_s == "":
        if f'"{k}": ""' in norm_out or f'"{k}": null' in norm_out:
            return True
    elif f'"{k}": {raw_s}' in norm_out or f'"{k}": "{v}"' in norm_out:
        return True

    # Handle structured JSON/JS array or dict values (e.g. `unusual_contracts_json: [{...}]` or `price_target: {consensus: 210.6}`)
    embedded = _parse_embedded_json_value(raw_s)
    if embedded is not None:
        qv: Any = embedded
    else:
        vl = v.lower()
        if vl == "true":
            qv = True
        elif vl == "false":
            qv = False
        elif vl == "null" or vl == "none":
            qv = None
        else:
            qv = v

    kl = k.lower()
    for pd in all_packet_dicts:
        if k in pd and _json_values_equal(qv, pd[k]):
            return True
        if kl != k and kl in pd and _json_values_equal(qv, pd[kl]):
            return True

    # Fallback for truncated outer JSON arrays (e.g. `unusual_contracts_json: [{...}]` inside [:1600]-sliced output):
    # require the exact key-array opener `"<k>": [` AND every dict element to match a parsed packet dict verbatim
    if isinstance(embedded, list) and embedded and all(isinstance(it, dict) for it in embedded):
        if f'"{k}": [' in norm_out and all(
            any(_dict_is_subset(it, pd) for pd in all_packet_dicts) for it in embedded
        ):
            return True
    return False


def _is_substantive_single_quote(q: str) -> bool:
    if len(q) >= SUBSTANTIVE_QUOTE_LEN:
        return True
    if len(q) >= MIN_SUBSTRING_LEN and _HAS_DIGIT_RE.search(q):
        return True
    if len(q) >= MIN_STRUCTURED_KV_LEN and (
        _STRUCTURED_JSON_KV_RE.match(q) or _UNQUOTED_STRUCTURED_KV_RE.match(q)
    ):
        return True
    return False


def _single_quote_matches(
    q: str,
    norm_out: str,
    ws_out: str,
    ws_out_lower: str,
    all_packet_dicts: list[dict[str, Any]],
) -> bool:
    if len(q) < MIN_SUBSTRING_LEN:
        return any(line.strip() == q for line in norm_out.splitlines())

    if not _is_substantive_single_quote(q):
        # Short prose is accepted ONLY if it equals an ENTIRE JSON string field verbatim (e.g. a full headline title)
        nq = _collapse_ws(q.strip('"'))
        for pd in all_packet_dicts:
            for v in pd.values():
                if isinstance(v, str) and _collapse_ws(_normalize_unicode_escapes(v)) == nq:
                    return True
        return any(line.strip() == q for line in norm_out.splitlines())

    if q in norm_out:
        return True

    # Whitespace-collapsed verbatim match (handles wrapped lines / multi-spaces)
    ws_q = _collapse_ws(q)
    if ws_q and ws_q in ws_out:
        return True

    # Long prose verbatim match (handles sentence-initial capitalization like "The Company..." vs "the Company...")
    if len(ws_q) >= 40 and '":' not in ws_q and ws_q.lower() in ws_out_lower:
        return True

    # Allow unquoted JSON key (`short_pct_of_float: 0.0144`) ONLY if exact JSON `"key": value` exists in packet
    m = _UNQUOTED_KV_RE.match(q)
    if m:
        k, v = m.group(1), m.group(2).strip()
        if _unquoted_kv_matches(k, v, norm_out, all_packet_dicts):
            return True

    return False


def _quote_variants(raw_q: str) -> list[str]:
    """Generates exact, non-destructive wrapper-stripped forms (e.g. stray trailing comma or outer quotes/braces)."""
    base = _normalize_unicode_escapes(raw_q.strip())
    if not base:
        return []
    seen: list[str] = []

    def _add(s: str) -> None:
        s = s.strip()
        if s and s not in seen:
            seen.append(s)

    _add(base)
    no_comma = base.rstrip(",").strip()
    _add(no_comma)

    # Restore accidentally dropped leading quote on JSON KV (`position_action": "INCREASED"`)
    if _MISSING_LEADING_QUOTE_RE.match(no_comma):
        _add('"' + no_comma)

    # Strip matching outer braces `{...}` or outer quotes `"..."`
    if len(no_comma) >= 4 and no_comma[0] == "{" and no_comma[-1] == "}":
        _add(no_comma[1:-1].strip())
    if len(no_comma) >= 4 and no_comma[0] == '"' and no_comma[-1] == '"' and '":' not in no_comma:
        _add(no_comma[1:-1].strip())

    return seen


def _line_matches_output(
    quote: str,
    norm_out: str,
    ws_out: str,
    ws_out_lower: str,
    all_packet_dicts: list[dict[str, Any]],
    *,
    allow_ellipsis_split: bool = True,
) -> bool:
    variants = _quote_variants(quote)
    if not variants:
        return False

    for q in variants:
        if _single_quote_matches(q, norm_out, ws_out, ws_out_lower, all_packet_dicts):
            return True

    # Structural JSON dict / nested subset match (exact keys + exact values)
    for q in variants:
        if '":' in q:
            qdict = _try_parse_json_dict(q)
            if qdict and _dict_has_substantive_content(qdict, q):
                if _json_dict_matches_packet(qdict, all_packet_dicts):
                    return True

    # Comma-separated quoted JSON "key": value pairs picked from the packet ONLY if EVERY pair matches verbatim
    for q in variants:
        if '":' in q and "," in q and _is_substantive_single_quote(q):
            parts = [p.strip().strip("{}") for p in _JSON_KV_SPLIT_RE.split(q) if p.strip()]
            if len(parts) >= 2 and all(
                len(p) >= 6 and (p in norm_out or _collapse_ws(p) in ws_out) for p in parts
            ):
                return True

    # Comma-separated unquoted `k1: v1, k2: v2` lists (optionally preceded by a bare entity name like `BVF Inc.`)
    for q in variants:
        if ":" in q and "," in q and _is_substantive_single_quote(q):
            parts = [p.strip().strip("{}") for p in _UNQUOTED_MULTI_KV_SPLIT_RE.split(q) if p.strip()]
            if len(parts) >= 2:
                all_ok = True
                kv_count = 0
                for idx, part in enumerate(parts):
                    m = _UNQUOTED_KV_RE.match(part)
                    if m:
                        kv_count += 1
                        if not _unquoted_kv_matches(m.group(1), m.group(2), norm_out, all_packet_dicts):
                            all_ok = False
                            break
                    elif idx == 0 and len(part) >= 4:
                        # Leading bare entity value (e.g. `BVF Inc., fund_style: biotech_specialist, ...`)
                        clean_lead = part.strip('"').strip("'")
                        if f'"{clean_lead}"' not in norm_out and clean_lead not in norm_out:
                            all_ok = False
                            break
                    else:
                        all_ok = False
                        break
                if all_ok and kv_count >= 1:
                    return True

    # Safe ellipsis splitting (`...`): ONLY when EVERY segment matches verbatim and at least one is substantive
    # (allows `Millennium Management LLC... position_action: INCREASED` while still blocking fabricated entities/values)
    if allow_ellipsis_split:
        primary = variants[0]
        if "..." in primary:
            segs = [s.strip().strip(",").strip() for s in primary.split("...") if s.strip().strip(",")]
            if len(segs) >= 2 and any(_is_substantive_single_quote(s) for s in segs):
                all_segs_ok = True
                for s in segs:
                    if _is_substantive_single_quote(s):
                        if not _line_matches_output(
                            s, norm_out, ws_out, ws_out_lower, all_packet_dicts, allow_ellipsis_split=False
                        ):
                            all_segs_ok = False
                            break
                    elif len(s) >= MIN_SUBSTRING_LEN:
                        # Bare entity name segment (e.g. `Millennium Management LLC`) must exist verbatim as a JSON value
                        clean_ent = s.strip('"').strip("'")
                        if f'"{clean_ent}"' not in norm_out and clean_ent not in norm_out:
                            all_segs_ok = False
                            break
                    else:
                        all_segs_ok = False
                        break
                if all_segs_ok:
                    return True

    return False


def verify_fact_provenance(
    evidence_quotes: list[str],
    recorded_tool_outputs: list[str],
    prior_agent_inputs: list[str] | None = None,
) -> ProvenanceCheckResult:
    """Verifies that all non-blank evidence quotes come verbatim from real tool outputs.

    Rejects:
      - Empty evidence lists
      - More than MAX_EVIDENCE_LINES lines
      - Quotes that were merely echoed from the agent's own prior inputs
      - Quotes not present in any recorded tool output from the run
    """
    cleaned = [q.strip() for q in evidence_quotes if q and q.strip()]
    if not cleaned:
        return ProvenanceCheckResult(False, "no_evidence_quotes", 0, 0)
    if len(cleaned) > MAX_EVIDENCE_LINES:
        return ProvenanceCheckResult(False, "too_many_evidence_lines", 0, len(cleaned))
    if not recorded_tool_outputs:
        return ProvenanceCheckResult(False, "no_recorded_tool_outputs", 0, len(cleaned))

    agent_inputs = prior_agent_inputs or []
    joined_out = "\n".join(_normalize_unicode_escapes(out) for out in recorded_tool_outputs)
    ws_out = _collapse_ws(joined_out)
    ws_out_lower = ws_out.lower()

    # Extract all JSON dicts from raw recorded tool outputs once for strict structural subset checks
    all_packet_dicts: list[dict[str, Any]] = []
    for raw_out in recorded_tool_outputs:
        for obj in _extract_json_objects(raw_out):
            all_packet_dicts.extend(_iter_dicts(obj))

    matched = 0
    for quote in cleaned:
        # Anti-echo guard: reject lines the model itself injected into an earlier input
        if any(quote in inp for inp in agent_inputs):
            return ProvenanceCheckResult(
                False,
                f"echoed_from_agent_input: {quote[:60]}",
                matched,
                len(cleaned),
            )
        if not _line_matches_output(quote, joined_out, ws_out, ws_out_lower, all_packet_dicts):
            return ProvenanceCheckResult(
                False,
                f"unmatched_quote: {quote[:60]}",
                matched,
                len(cleaned),
            )
        matched += 1

    return ProvenanceCheckResult(True, "verified", matched, len(cleaned))
