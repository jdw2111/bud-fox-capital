from bfc.ingest.sec_intelligence import compute_structured_filing_diff


def test_structured_filing_diff_separates_risk_factors_mda_and_term_deltas():
    prev_row = {
        "form_type": "10-Q",
        "sections": {
            "risk_factors": (
                "Our global supply chain depends on third-party semiconductor foundries in Asia and Europe. "
                "We face routine litigation related to intellectual property claims in various jurisdictions. "
                "Legacy currency volatility across emerging markets could modestly impact quarterly revenue."
            ),
            "mda": (
                "Revenue grew 14 percent year over year driven by enterprise cloud subscriptions and steady retention. "
                "Gross margin remained stable at 72 percent with disciplined operating expense management across regions."
            ),
        },
        "full_text": "",
    }
    new_row = {
        "form_type": "10-Q",
        "sections": {
            "risk_factors": (
                "Our global supply chain depends on third-party semiconductor foundries in Asia and Europe. "
                "Recently enacted tariff increases and stricter export control restrictions on advanced chips could cause severe margin compression and supply disruption. "
                "Additionally, our auditors identified a material weakness in internal controls over inventory valuation during the quarter."
            ),
            "mda": (
                "Revenue grew 14 percent year over year driven by enterprise cloud subscriptions and steady retention. "
                "However, customer spending slowdown and restructuring charges reduced operating margin by 310 basis points sequentially."
            ),
        },
        "full_text": "",
    }

    res = compute_structured_filing_diff(prev_row, new_row)
    assert res["risk_factors_novelty"] is not None and res["risk_factors_novelty"] > 10.0
    assert res["mda_novelty"] is not None and res["mda_novelty"] > 10.0
    assert res["risk_word_delta"] > 0

    deltas = res["risk_term_deltas"]
    assert deltas.get("tariff", 0) >= 1
    assert deltas.get("export control", 0) >= 1
    assert deltas.get("material weakness", 0) >= 1
    assert deltas.get("margin compression", 0) >= 1
    assert deltas.get("litigation", 0) == -1

    sdiff = res["section_diffs"]
    assert any("tariff" in s.lower() or "material weakness" in s.lower() for s in sdiff["risk_factors_added"])
    assert any("litigation" in s.lower() or "currency volatility" in s.lower() for s in sdiff["risk_factors_removed"])
    assert any("restructuring" in s.lower() or "slowdown" in s.lower() for s in sdiff["mda_added"])
    assert any(ex.startswith("[RISK+]") for ex in res["added_excerpts"])
