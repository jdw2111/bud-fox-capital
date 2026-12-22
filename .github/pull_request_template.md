## Summary

<!-- Describe what this PR changes and why it improves Bud Fox Capital. Keep PRs focused on a single desk, connector, feature, or fix. -->

## Type of Change

- [ ] New Specialist Desk (`desks/*.yaml`)
- [ ] New Data Connector Plug-In (`connectors/`)
- [ ] Paper Broker Adapter (`PaperBrokerAdapter`)
- [ ] Core Engine / Risk Gate / Provenance / UI Improvement
- [ ] Bug Fix / Documentation

## Verification

- [ ] Ran `pytest -q` locally and all unit tests pass
- [ ] Added/updated tests under `tests/` for new behavior

## Architectural & Safety Checklist

- [ ] **Paper-Trading Only:** No real-money brokerage URLs or bypassing of paper-endpoint safety guards (`validate_paper_alpaca_url`)
- [ ] **Strict Desk Information Walls:** Any new specialist desk declares a tight domain-specific `evidence_sources` allowlist (no cross-domain echo chambers)
- [ ] **Verifiable Provenance:** Any new data connector emits SHA-256 verifiable snapshots compatible with `bfc/provenance.py`
- [ ] **Zero Mandatory Paywalls:** Core functionality continues to run 100% free out of the box (paid keys degrade gracefully)

## AI-Assistance Disclosure

- [ ] No AI coding tools used
- [ ] AI-assisted — I have personally reviewed, tested, and understand every line in this PR
