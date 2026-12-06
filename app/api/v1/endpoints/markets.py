"""Expose public marketplace country choices."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.modules.market.repository import DatabaseCountryReader, MarketCountry

router = APIRouter(prefix="/market", tags=["Markets"])


@router.get("/countries")
def list_countries(db: Annotated[Session, Depends(get_db)]) -> list[MarketCountry]:
    """List active markets and their dialing codes.

    For signup, login, recovery, and seller applications, use the returned `code`
    as `country_code` (for example `NP`). You do not need to copy `country_id`
    into those requests. Use `phone_country_code` as the prefix for an
    optional international phone number.
    """
    return DatabaseCountryReader(db).list_active()
