# Progress ledger

Setup checkpoint (plan section 11.2)
- Claude Code CLI: 2.1.318
- Driver: Sonnet 5.5 (claude-sonnet-5-5)
- Workers: Agent tool with model=haiku (Haiku 5.5), effort=medium, requested explicitly by the user.
  Note: the harness agent tool exposes only the alias `haiku`; exact ID mapping is not verifiable from inside the session.
- Host observations: Docker server 28.3.3 present; Python 3.12.3 (plan pins 3.12.14); `uv` NOT installed (MVP-001/002 must address).
