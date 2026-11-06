"""Pydantic 2 request/response DTOs for the HTTP API (plan section 7).

These are API models, never ORM models. Domain commands and views are converted with
their ``to_domain`` helpers; the domain layer never imports this package.
"""
