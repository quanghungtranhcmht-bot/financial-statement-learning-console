# Roadmap

This roadmap reflects design priorities rather than delivery dates.

---

## Near-term
- Stabilize evidence schema (cell-level provenance)
- Improve diagnostics messaging (why detection failed)
- Expand toy fixtures for regression testing
- Clarify issuer override diff / review workflow

---

## Open design problem (actively seeking ideas)
### Dynamic statement headers
Challenges include:
- multi-row headers
- merged cells
- asymmetric comparative periods
- footnote-aligned columns

Deterministic approaches and formal parsing ideas are welcome.

---

## Medium-term
- Better scan-window narrowing for weak or missing TOCs
- Optional OCR adapter (kept separate and opt-in)
- Multi-period validation (FY vs quarterly/YTD enforcement)

---

## Long-term
- Pluggable extraction engines
- Issuer-scoped learning lifecycle (propose → review → promote → rollback)
- Integration with downstream KPI engines (separate repositories)
