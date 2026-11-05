"""FastAPI dependencies shared by routers."""

from __future__ import annotations

from fastapi import Request

from dkms.config import Settings


def get_settings(request: Request) -> Settings:
    settings = request.app.state.settings
    if not isinstance(settings, Settings):
        raise RuntimeError("application settings are not configured")
    return settings
