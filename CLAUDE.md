@AGENTS.md

# DKMS development with Claude Code

Main driver: Sonnet. Implementation worker: dkms-implementer,
Haiku 5.5 at medium effort. One implementation worker at a time.

Baseline: docs/design/DKMS_Technical_Design_v0.4.0.md
Backlog: docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md
Stage 1.1 backlog: docs/plan/DKMS_Stage1.1_Implementation_Issues.md
Progress: docs/progress.md

Before assigning work, read backlog sections 2–8 and the complete issue.
Follow section 9 dependencies. Preserve immutable originals, tenant-safe SQL,
flat collections, fenced publication, pinned dependencies and short DB
transactions. Application runtime embeddings remain BGE-M3.

Use the named dkms-implementer worker. Give it exact issue/subtask scope,
relevant contracts, allowed files and acceptance/validation requirements.
No recursive delegation, concurrent code writers or worker self-acceptance.

The Sonnet driver reviews diffs and test evidence, accepts or returns fixes,
updates the accepted progress ledger and creates the issue commit.
Do not label blocked/skipped required tests as passed. Do not claim the MVP
is complete without real OCR/embedding and release-gate evidence.
