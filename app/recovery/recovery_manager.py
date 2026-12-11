from __future__ import annotations

from app.database.repository import Repository


def run_startup_recovery(repo: Repository) -> list[str]:
    """Restores safe states for any videos interrupted during a previous crash."""
    return repo.recover_interrupted()
