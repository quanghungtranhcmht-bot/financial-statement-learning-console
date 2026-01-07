# Contributing

Contributions are welcome — especially around open structural problems in
deterministic financial statement parsing.

## Core principles (non-negotiable)
- Separation of concerns:
  extraction ≠ normalization ≠ calculation ≠ visualization
- Deterministic logic first
- Numeric values must never be altered
- Every value must remain traceable to:
  PDF → page → evidence artifact

## Areas where help is welcome
- Deterministic parsing of dynamic / multi-row headers
- Table grammar design
- Evidence-preserving normalization
- Diagnostics clarity and failure explanation
- Test coverage using toy fixtures

## What to avoid
- Heuristics that silently “guess” column meaning
- Issuer-specific hacks in core logic
  (issuer overrides belong in signature packs only)

## How to contribute
1. Fork the repository
2. Create a feature or design branch
3. Add tests where applicable
4. Open a pull request with:
   - problem description
   - deterministic approach
   - tradeoffs

## Design discussions
If you’re unsure about implementation, open a discussion or issue tagged
`design-discussion`.