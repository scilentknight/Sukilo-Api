"""Expose public marketplace country choices."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.modules.market.repository import DatabaseCountryReader, MarketCountry

router = APIRouter(prefix="/market", tags=["Markets"])


@router.get("/countries")
def list_countries(db: Annotated[Session, Depends(get_db)]) -> list[MarketCountry]:
    """List active markets, dialing codes, and language choices.

    For signup, login, recovery, and seller applications, use the returned `code`
    as `country_code` (for example `NP`). You do not need to copy `country_id`
    into those requests. Use `phone_country_code` as the prefix for an
    optional international phone number. `languages` lists the enabled English
    and local choices when configured; send the chosen `locale_code` in API
    requests. For Nepal, `NP` is the country code and `ne` is the Nepali
    language code; use `ne-NP` or `en-NP` as the locale.
    """
    return DatabaseCountryReader(db).list_active()
