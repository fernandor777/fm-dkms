"""Application services: use-case transactions over repositories and object IO (plan 8.1).

Services own the short ``Session.begin()`` boundaries. Repositories never commit. No database
transaction is ever open while an object store, parser or model is called.
"""
