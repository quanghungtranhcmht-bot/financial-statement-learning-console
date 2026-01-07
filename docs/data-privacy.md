# Data Privacy & Handling

This project processes financial statement PDFs provided by the user and produces
deterministic extraction artifacts for analysis and diagnostics.

## What data is processed
- Input documents supplied by the user (e.g., 10-K / 10-Q PDFs)
- Intermediate extraction artifacts (page detections, table coordinates)
- Normalized outputs (RAW_INPUT CSV)
- Diagnostic metadata (scores, yield, drop reasons)

## What is stored locally
Each run is identified by a `run_id`. Depending on configuration, the following
may be written to disk:

- `run.json` – configuration snapshot, hashes, timestamps
- `diagnostics.json` – detection scores, yield metrics, failure explanations
- `merged_signatures.json` – default + issuer-scoped signature overrides
- Evidence artifacts (page images, bounding boxes, cell anchors)

No data is transmitted externally by default.

## What is NOT collected
- No user telemetry
- No analytics or usage tracking
- No automatic uploads to third-party services
- No modification of extracted numeric values

## Local state & version control
The following should **not** be committed to version control:
- `artifacts/`
- `runs/`
- `fs_learning.sqlite`
- real issuer PDFs

A `.gitignore` file is provided to prevent accidental commits.

## Sensitive data guidance
If processing sensitive or non-public documents:
- Store run artifacts on encrypted storage
- Disable evidence image export if required
- Avoid sharing run folders externally

## Security & disclosure
If you identify a security or privacy issue, please report it privately rather than
opening a public issue.
