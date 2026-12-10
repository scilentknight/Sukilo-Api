"""Verify the documented API entry points and field validation."""

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.endpoints.auth import get_identity_application, router
from app.main import app
from tests.password_fixtures import make_test_password


def test_swagger_serves_branded_assets_without_changing_openapi() -> None:
    """Serve the themed reference and preserve the public API specification."""
    client = TestClient(app)
    page = client.get("/docs")
    assert page.status_code == 200
    assert 'href="/docs/assets/swagger.css"' in page.text
    assert 'href="/docs/assets/favicon.svg"' in page.text
    assert '"displayRequestDuration": true' in page.text
    stylesheet = client.get("/docs/assets/swagger.css")
    assert stylesheet.status_code == 200 and "text/css" in stylesheet.headers["content-type"]
    assert "Nunito" in stylesheet.text
    assert client.get("/docs/assets/favicon.svg").status_code == 200
    assert client.get("/docs/oauth2-redirect").status_code == 200
    assert client.get("/redoc").status_code == 200
    assert "/docs" not in client.get("/openapi.json").json()["paths"]


def test_swagger_resolves_assets_under_proxy_prefix() -> None:
    """Use the proxy root path for the schema, stylesheet, and OAuth redirect."""
    page = TestClient(app, root_path="/gateway").get("/docs")
    assert page.status_code == 200
    assert "/gateway/openapi.json" in page.text
    assert "/gateway/docs/assets/swagger.css" in page.text
    assert "/gateway/docs/oauth2-redirect" in page.text


def test_swagger_documents_separate_portals_and_bearer_auth() -> None:
    """Advertise seller auth separately and show authorization on protected routes."""
    spec = app.openapi()
    paths = spec["paths"]
    for portal in ("auth", "vendor"):
        for operation in ("register", "login", "otp/verify", "password/forgot", "password/reset"):
            assert f"/api/v1/{portal}/{operation}" in paths
    assert paths["/api/v1/me"]["get"]["security"] == [{"SukiloBearer": []}]
    login = paths["/api/v1/vendor/login"]["post"]
    assert "security" not in login
    assert "seller account credentials" in login["responses"]["401"]["description"]
    registration = paths["/api/v1/vendor/register"]["post"]
    assert "separate seller account" in registration["description"]
    assert "403" in paths["/api/v1/vendor/applications"]["post"]["responses"]
    verify = paths["/api/v1/vendor/otp/verify"]["post"]
    examples = verify["requestBody"]["content"]["application/json"]["examples"]
    assert examples["reset"]["value"]["purpose"] == "RESET"
    assert "password_reset" in verify["responses"]["200"]["content"]["application/json"]["examples"]


def test_swagger_groups_step_up_with_its_verification() -> None:
    """Make both steps for sensitive approvals discoverable without changing API URLs."""
    spec = app.openapi()
    paths = spec["paths"]
    tag = "Step-up verification"
    assert tag in {item["name"] for item in spec["tags"]}
    request = paths["/api/v1/auth/step-up/request"]["post"]
    assert request["tags"] == [tag]
    verify = paths["/api/v1/auth/otp/verify"]["post"]
    assert set(verify["tags"]) == {tag, "Customer authentication"}
    example = verify["requestBody"]["content"]["application/json"]["examples"]["country_admin_approval"]["value"]
    assert example["purpose"] == "STEP_UP"
    assert example["action_class"] == "iam.assignment.grant"
    vendor_verify = paths["/api/v1/vendor/otp/verify"]["post"]
    assert tag not in vendor_verify["tags"]
    requirements = paths["/api/v1/admin/country-admin-onboarding/requirements/{country_code}"]["get"]
    assert requirements["tags"] == ["Super Admin — Review Country Admin Applications"]


def test_swagger_shows_vendor_review_action_classes_where_used() -> None:
    """Advertise matching examples and headers for each vendor review decision."""
    paths = app.openapi()["paths"]
    request = paths["/api/v1/auth/step-up/request"]["post"]
    verify = paths["/api/v1/auth/otp/verify"]["post"]
    request_examples = request["requestBody"]["content"]["application/json"]["examples"]
    verify_examples = verify["requestBody"]["content"]["application/json"]["examples"]
    assert request_examples["country_admin_approval"]["value"]["action_class"] == "iam.assignment.grant"
    for action, example, action_class in (
        ("approve", "vendor_approval", "vendor.application.approve"),
        ("reject", "vendor_rejection", "vendor.application.reject"),
        ("request-info", "vendor_request_info", "vendor.application.review"),
    ):
        assert request_examples[example]["value"]["action_class"] == action_class
        assert verify_examples[example]["value"]["action_class"] == action_class
        assert verify_examples[example]["value"]["purpose"] == "STEP_UP"
        operation = paths[f"/api/v1/vendor/reviews/{{vendor_country_id}}/{action}"]["post"]
        grant = next(p for p in operation["parameters"] if p["name"] == "X-Step-Up-Grant")
        assert f"`{action_class}`" in grant["description"]


def test_swagger_prefills_vendor_approval_on_shared_otp_verification() -> None:
    """Include the action class in Swagger's first verification example."""
    spec = TestClient(app).get("/openapi.json").json()
    verify = spec["paths"]["/api/v1/auth/otp/verify"]["post"]
    examples = verify["requestBody"]["content"]["application/json"]["examples"]
    default_key, default_example = next(iter(examples.items()))
    assert default_key == "vendor_approval"
    assert default_example["value"]["purpose"] == "STEP_UP"
    assert default_example["value"]["action_class"] == "vendor.application.approve"
    assert examples["register"]["value"]["purpose"] == "REGISTER"
    assert examples["reset"]["value"]["purpose"] == "RESET"


def test_swagger_separates_vendor_staff_applicant_and_owner_workflows() -> None:
    """Document applicant-facing routes and keep owner routes in their own section."""
    paths = app.openapi()["paths"]
    root = "/api/v1/vendor/team"
    applicant = f"{root}/onboarding/{{invitation_id}}"
    owner = f"{root}/applications/{{invitation_id}}"
    for path, method in (("/accept", "post"), ("", "get"), ("/evidence", "put"), ("/submit", "post")):
        assert paths[applicant + path][method]["tags"] == ["Vendor Owner & Staff — My Application"]
    for path, method in (("", "get"), ("/evidence", "get"), ("/decision", "post"), ("/role", "patch")):
        assert paths[owner + path][method]["tags"] == ["Vendor Owner — Review Staff Applications"]
    assert f"{root}/invitations/{{invitation_id}}/accept" not in paths
    assert "/api/v1/vendor/staff/invitations" not in paths
    assert "put" not in paths[owner + "/evidence"]
    assert paths["/api/v1/vendor/login"]["post"]["tags"] == ["Vendor Owner & Staff — Authentication"]


def test_swagger_groups_operations_by_workflow() -> None:
    """Keep distinct workflows easy to locate and avoid unused category headings."""
    spec = app.openapi()
    paths = spec["paths"]
    expected = {
        ("get", "/me"): "Customer profile and preferences",
        ("post", "/me/addresses"): "Customer addresses",
        ("get", "/me/data-exports/{export_request_id}"): "Customer privacy",
        ("post", "/vendor/applications"): "Vendor onboarding",
        ("post", "/vendor/payout-accounts/{payout_account_id}/verify"): "Vendor payouts",
        ("get", "/catalog/categories"): "Catalog categories and brands",
        ("post", "/catalog/products/{product_id}/moderate"): "Catalog products and moderation",
        ("post", "/catalog/offers/{offer_id}/publish"): "Catalog offers",
        ("post", "/admin/super-admin/login"): "Super Admin authentication",
        ("post", "/admin/country-team/login"): "Country Admin & Staff — Authentication",
        ("get", "/admin/country-team/onboarding/me"): "Country Admin & Staff — My Application",
        ("post", "/admin/countries/{country_code}/staff/applications"): "Country Admin — Review Staff Applications",
        ("get", "/admin/countries"): "Admin dashboards",
        ("get", "/admin/vendor-applications"): "Admin marketplace records",
        ("get", "/admin/catalog/offers"): "Admin catalog records",
    }
    for (method, path), tag in expected.items():
        assert paths[f"/api/v1{path}"][method]["tags"] == [tag]
    declared = [item["name"] for item in spec["tags"]]
    used = {tag for methods in paths.values() for op in methods.values() for tag in op["tags"]}
    assert set(declared) == used
    assert len(declared) == len(used)
    assert declared.index("Super Admin authentication") < declared.index("Super Admin — Review Country Admin Applications")
    applicant = paths["/api/v1/admin/country-team/onboarding/me"]["get"]
    assert applicant["security"] == [{"CountryOnboardingToken": []}]
    assert declared[-2:] == ["Health", "Vectors"]


def test_swagger_documents_customer_social_login() -> None:
    """Keep Google and Apple discoverable as public customer auth routes."""
    spec = app.openapi()
    paths = spec["paths"]
    start = paths["/api/v1/auth/social/{provider}/challenge"]["post"]
    login = paths["/api/v1/auth/social/{provider}/login"]["post"]
    assert "security" not in start and "security" not in login
    assert "requestBody" not in start
    assert "`google`" in start["parameters"][0]["description"]
    assert {"401", "409", "422", "503"} <= set(login["responses"])
    request = spec["components"]["schemas"]["SocialLoginRequest"]
    assert set(request["required"]) == {"challenge_token", "id_token", "country_code"}
    assert request["properties"]["locale_code"]["default"] == "en"
    assert "/api/v1/vendor/social/{provider}/login" not in paths


def test_swagger_describes_every_parameter_and_request_field() -> None:
    """Keep the request reference complete as endpoints and fields change."""
    spec = app.openapi()
    schemas = spec["components"]["schemas"]
    tags = {tag["name"] for tag in spec["tags"]}
    visited: set[str] = set()
    for path, methods in spec["paths"].items():
        for operation in methods.values():
            assert operation["tags"][0] in tags, path
            for parameter in operation.get("parameters", []):
                assert "\n\n**Type and constraints:**" in parameter["description"], (path, parameter["name"])
            for media in operation.get("requestBody", {}).get("content", {}).values():
                assert "| Field | Required | Type and constraints | Default | Description |" in operation["description"]
                _assert_described_fields(media["schema"], schemas, visited)


def _assert_described_fields(
    schema: dict[str, Any], schemas: dict[str, Any], visited: set[str],
) -> None:
    if ref := schema.get("$ref"):
        if ref not in visited:
            visited.add(ref)
            _assert_described_fields(schemas[ref.rsplit("/", 1)[-1]], schemas, visited)
        return
    for name, field in schema.get("properties", {}).items():
        assert field.get("description"), name
        _assert_described_fields(field, schemas, visited)
    if "items" in schema:
        _assert_described_fields(schema["items"], schemas, visited)
    for key in ("anyOf", "allOf", "oneOf"):
        for member in schema.get(key, []):
            _assert_described_fields(member, schemas, visited)


def test_swagger_displays_actual_defaults_constraints_and_errors_inline() -> None:
    """Show required fields, nullable fields, nested values, files, and defaults."""
    spec = app.openapi()
    paths = spec["paths"]
    register = paths["/api/v1/vendor/register"]["post"]
    assert "| `password` | Yes | string; min. 8 characters; max. 128 characters | — |" in register["description"]
    assert "| `phone_e164` | No |" in register["description"]
    assert "does not confirm" in register["responses"]["202"]["description"]
    assert "dev_code" not in spec["components"]["schemas"]["ChallengeAcceptedResponse"]["example"]
    verify = paths["/api/v1/vendor/otp/verify"]["post"]
    assert "| `code` | Yes | string; 6 digits |" in verify["description"]
    errors = verify["responses"]["400"]["content"]["application/json"]["examples"]
    assert errors["incorrect_code"]["value"] == {"detail": "Incorrect code. Enter the latest code you received."}
    warehouse = paths["/api/v1/vendor/warehouses"]["post"]["description"]
    assert "| `fulfillment_enabled` | No | boolean | `false` |" in warehouse
    catalog = paths["/api/v1/catalog/products"]["post"]["description"]
    assert "| `attributes` | No | array of object | `[]` |" in catalog
    assert "| `attributes[].attribute_id` | Yes | UUID |" in catalog
    assert "| `images` | Yes | array of file |" in paths["/api/v1/products"]["post"]["description"]
    query = paths["/api/v1/products"]["get"]["parameters"]
    limit = next(parameter for parameter in query if parameter["name"] == "limit")
    assert not limit["required"] and "**Default:** `50`" in limit["description"]
    assert "422" not in paths["/api/v1/market/countries"]["get"]["responses"]
    issue = register["responses"]["422"]["content"]["application/json"]["example"]["detail"][0]
    assert issue["loc"] == ["body", "email"] and issue["type"] == "missing"


def test_swagger_offers_a_file_picker_for_seller_evidence() -> None:
    """Document a single multipart request with a required binary file."""
    spec = app.openapi()
    endpoint = spec["paths"]["/api/v1/vendor/applications/{vendor_country_id}/documents"]["post"]
    content = endpoint["requestBody"]["content"]
    assert set(content) == {"multipart/form-data"}
    multipart = content["multipart/form-data"]["schema"]
    assert set(multipart["required"]) == {"file", "document_type"}
    assert multipart["properties"]["file"]["format"] == "binary"
    assert "content_base64" not in multipart["properties"]
    assert "| `file` | Yes | file |" in endpoint["description"]


def test_validation_error_explains_the_field_without_reflecting_input() -> None:
    """Show an actionable error on a non-auth endpoint too."""
    client = TestClient(app)
    response = client.get("/api/v1/products?limit=not-the-right-type")
    assert response.status_code == 422
    issue = response.json()["detail"][0]
    assert issue["loc"] == ["query", "limit"]
    assert "whole number" in issue["msg"]
    assert "not-the-right-type" not in response.text


def test_auth_validation_explains_malformed_identifier_and_numeric_code() -> None:
    """Provide concrete corrections without exposing credentials."""
    app_stub = FastAPI()
    app_stub.include_router(router, prefix="/api/v1")
    app_stub.dependency_overrides[get_identity_application] = object
    client = TestClient(app_stub)
    password = make_test_password()
    login = client.post("/api/v1/auth/login", json={
        "identifier": "not-an-email", "password": password, "country_code": "NP",
    })
    assert login.status_code == 422
    assert login.json()["detail"][0]["loc"] == ["body", "identifier"]
    assert "registered email" in login.json()["detail"][0]["msg"]
    assert password not in login.text
    verify = client.post("/api/v1/auth/otp/verify", json={
        "challenge_id": "48d408c4-5e29-4584-a4bd-4eb1a6b75b63", "purpose": "REGISTER", "code": 42681,
    })
    assert verify.status_code == 422
    assert verify.json()["detail"][0]["loc"] == ["body", "code"]
    assert '"042681"' in verify.json()["detail"][0]["msg"]
