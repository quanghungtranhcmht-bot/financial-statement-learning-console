> **TL;DR**  
> A **deterministic desktop application** that ingests SEC 10-K / 10-Q PDFs and outputs  
> **traceable, KPI-ready financial data (RAW_INPUT)** with:
> - explainable diagnostics (why extraction worked or failed)
> - issuer-scoped “learning” that never alters numbers
> - full provenance (PDF → page → table → row)
>
> Built for **auditability, reproducibility, and correctness** — not AI guesswork.

# Financial Statement Learning Console (Deterministic)

A deterministic system for ingesting U.S. SEC 10-K / 10-Q PDFs and producing
**traceable, KPI-ready RAW_INPUT** with explainable diagnostics and issuer-scoped learning.

This project is designed for **correctness, reproducibility, and auditability**.
It intentionally avoids AI inference of accounting meaning and never modifies
extracted numeric values.

---

## Design principles (non-negotiable)

- **Strict separation of concerns**  
  extraction ≠ normalization ≠ calculation ≠ visualization

- **Deterministic logic first**  
  No probabilistic inference of financial meaning.

- **Full traceability**  
  Every number must be traceable to:  
  PDF → page → extraction artifact → run_id

- **Safe learning only**  
  Learning proposes issuer-scoped signature changes; it never auto-edits data.

- **Correct period handling**  
  - 10-K: annual (FY)  
  - 10-Q: quarterly / YTD  
  - Balance sheets are point-in-time  
  - No mixing of FY and quarterly periods

---

## What this project does

### Core pipeline
- TOC anchoring to narrow scan windows
- Deterministic IS / BS / CF page detection  
  (gates + scoring + clustering)
- Table extraction to structured `RAW_INPUT.csv`
- Yield-aware confidence scoring  
  (e.g., zero rows ⇒ low confidence)
- Run-scoped artifact logging (`run_id`)

### Diagnostics & learning
- Explains *why* confidence is low (drop reasons, yield, evidence gaps)
- Issuer-scoped signature proposals (queued, never auto-applied)
- Replay + gating to compare baseline vs candidate signatures
- Promotion workflow with rollback

### Interface
- **Desktop application (PySide6)** — primary interface for end users and reviewers

---
## Desktop application (recommended)

The primary interface is a **standalone desktop application** built with PySide6.
It is designed for analysts and engineers who want a **local, inspectable, and
reproducible workflow** without relying on cloud services or notebooks.

Desktop features:
- Ingest & run pipeline in-process (no subprocess issues)
- Browse recent runs from local registry
- Preview detected pages and evidence
- Create and manage gold labels
- Apply issuer-only proposals and rerun

A Windows standalone build is provided in **GitHub Releases**.


---
## Screenshots

### 1) Ingest & Run (Desktop)
Runs the deterministic pipeline with issuer metadata and engine settings.

![Ingest & Run tab showing a successful run](assets/screenshots/01_ingest_run.png)

### 2) Runs & Evidence
Browse runs, inspect chosen pages for IS/BS/CF, and preview evidence.

![Runs & Evidence tab previewing detected statement pages](assets/screenshots/02_runs_evidence.png)

### 3) Diagnostics (yield-aware confidence + issuer-only fixes)
Explains why confidence is low and proposes issuer-scoped fixes (no auto-edits).

![Diagnostics tab showing ranked causes and proposed issuer-only fixes](assets/screenshots/03_diagnostics.png)

### 4) RAW_INPUT output (traceable to PDF page)
Example of KPI-ready RAW_INPUT with PDF page provenance.

![RAW_INPUT CSV preview with PDF_Page and source provenance columns](assets/screenshots/04_raw_input_csv.png)

## What this project intentionally does NOT do

- No KPI calculations (calculation engines belong downstream)
- No silent heuristics that “guess” column meaning
- No modification of extracted numeric values

---

## Repository structure (high level)

```
tools/                 Clean public entrypoints (CLI wrappers)
tools/legacy/          Internal scripts (kept intact for determinism)
fs_learning/           Learning, diagnostics, replay, signature logic
desktop_app/           PySide6 desktop application
labels/                Gold labels (issuer-scoped)
signature_packs/       Default + issuer signature packs
docs/                  Design, privacy, demo, roadmap
examples/              Copyright-safe demo inputs/outputs
```

---

## Quick start (CLI)

```bash
python tools/run_pipeline.py <pdf> \
  --company "NVIDIA" \
  --ticker NVDA \
  --form 10-K \
  --out_dir out \
  --enable_learning
```

Outputs include:
- `RAW_INPUT.csv`
- `run.json`
- `diagnostics.json`
- `merged_signatures.json`
- evidence artifacts (per run_id)

Re-running with the same inputs and configuration is deterministic.

---

## Artifacts & local state

Each run generates a unique `run_id` and may write:
- `run.json` (config snapshot, hashes)
- `diagnostics.json`
- `merged_signatures.json`
- evidence artifacts

Local state (not committed to Git):
- `fs_learning.sqlite`
- `artifacts/`
- real issuer PDFs

See `docs/data-privacy.md` for details.

---

## Known limitations & open design questions

### Dynamic financial statement headers (open problem)

Issuer financial statements vary widely:
- multi-row headers
- merged cells
- asymmetric comparative periods
- footnote-aligned columns

This project **does not** solve this using AI inference or guess-based heuristics.
Current handling relies on:
- deterministic grouping
- signature anchors
- issuer-scoped overrides

This works well for many issuers but does not yet generalize cleanly across all
layouts without violating determinism or traceability.

**Ideas and collaboration are very welcome**, especially around:
- deterministic header grammars
- compiler-style table parsing
- evidence-preserving normalization
- issuer-scoped learning strategies


---

## Roadmap

See `docs/roadmap.md` for planned work and open research questions.

---

## Contributing

Design-focused contributions are welcome.  
Please read `docs/contributing.md` before opening issues or pull requests.

---

## Disclaimer

This project is for technical and research purposes only.  
It is not investment advice and is not affiliated with the SEC or any issuer.

