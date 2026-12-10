"""Verify the documented administration workflow and its request formats."""

from fastapi import FastAPI

from app.api.v1.router import api_router


def test_admin_onboarding_routes_are_documented() -> None:
    """Expose the login, invitation, nominee evidence, and review APIs."""
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    spec = app.openapi()
    paths = spec["paths"]
    admin = "/api/v1/admin"
    assert "post" in paths[f"{admin}/super-admin/login"]
    login = paths[f"{admin}/country-admin/login"]["post"]
    schema = login["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema["discriminator"]["propertyName"] == "session_type"
    assert set(schema["discriminator"]["mapping"]) == {"onboarding", "admin"}
    applications = f"{admin}/country-admin-onboarding/applications"
    assert {"get", "post"} <= paths[applications].keys()
    detail = f"{applications}/{{application_id}}"
    assert "get" in paths[detail]
    assert "post" in paths[f"{detail}/decision"]
    nominee = f"{admin}/country-admin-onboarding/nominee"
    assert "post" in paths[f"{nominee}/accept"]
    assert f"{nominee}/login" not in paths
    assert "post" in paths[f"{nominee}/submit"]
    upload = paths[f"{nominee}/documents"]["post"]
    assert "multipart/form-data" in upload["requestBody"]["content"]


def test_only_market_scoped_logins_require_a_country_code() -> None:
    """Keep global Super Admin sign-in independent of market selection."""
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    spec = app.openapi()
    for path in ("/admin/super-admin/login", "/admin/country-admin/login", "/auth/login", "/vendor/login"):
        operation = spec["paths"][f"/api/v1{path}"]["post"]
        ref = operation["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        model = spec["components"]["schemas"][ref.rsplit("/", 1)[-1]]
        if path == "/admin/super-admin/login":
            assert set(model["required"]) == {"identifier", "password"}
            assert "country_code" not in model["properties"]
        else:
            assert "country_code" in model["required"]
