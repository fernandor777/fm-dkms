# DKMS repository instructions (common to all agents)

Project: DKMS Stage 1 MVP (CityHall GeoAI / GeoPermit). Python 3.12 modular monolith:
FastAPI API + separate worker, PostgreSQL/pgvector, S3-compatible originals, BGE-M3 embeddings.

- Baseline design: docs/design/DKMS_Technical_Design_v0.4.0.md
- Backlog and shared contracts (sections 2-8): docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md
- Stage 1.1 backlog: docs/plan/DKMS_Stage1.1_Implementation_Issues.md
- Progress ledger: docs/progress.md

Rules: no SQLite substitutes for PostgreSQL; no silent schema/API/version/model changes (write an ADR);
repositories never commit; no DB transaction across object IO/parsing/embedding; never mark
blocked or skipped required checks as passed; do not commit unless you are the driver.
