"""Read-only UI status for the broker-free Supertrend paper worker."""
import sqlite3
from fastapi import APIRouter, HTTPException
from backend.supertrend_paper import dashboard

router = APIRouter(prefix="/paper/supertrend", tags=["Supertrend paper"])


@router.get("")
def status(archive: bool = False):
    try:
        return dashboard(archive=archive)
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "Supertrend paper journal unavailable") from None
