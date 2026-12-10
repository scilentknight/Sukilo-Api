"""Compose the public v1 API routers."""

from fastapi import APIRouter

from app.api.v1.endpoints import (
    access,
    admin,
    admin_auth,
    auth,
    country_admin_onboarding,
    customers,
    health,
    markets,
    products,
    search,
    vectors,
    vendor_applications,
    vendor_reviews,
    vendor_staff,
    vendor_store,
    catalog_offers,
    catalog_taxonomy,
)
from app.core.api_routes import VALIDATION_RESPONSES

api_router = APIRouter(responses=VALIDATION_RESPONSES)
api_router.include_router(access.router)
api_router.include_router(admin.router)
api_router.include_router(admin_auth.router)
api_router.include_router(country_admin_onboarding.router)
api_router.include_router(country_admin_onboarding.staff_router)
api_router.include_router(country_admin_onboarding.applicant_router, prefix="/admin/country-team/onboarding")
api_router.include_router(
    country_admin_onboarding.applicant_router, prefix="/admin/country-staff/onboarding", include_in_schema=False,
)
api_router.include_router(auth.router)
api_router.include_router(auth.vendor_auth_router)
api_router.include_router(customers.router)
api_router.include_router(health.router)
api_router.include_router(markets.router)
api_router.include_router(products.router)
api_router.include_router(search.router)
api_router.include_router(vectors.router)
api_router.include_router(catalog_taxonomy.router)
api_router.include_router(catalog_offers.router)
api_router.include_router(vendor_applications.router)
api_router.include_router(vendor_reviews.router)
api_router.include_router(vendor_staff.router, prefix="/vendor/team")
api_router.include_router(vendor_staff.router, prefix="/vendor/staff", include_in_schema=False)
api_router.include_router(vendor_store.router)
