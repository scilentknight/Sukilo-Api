"""Organize the v1 Swagger reference and describe the actual request contracts."""

from typing import Any

from fastapi import FastAPI

from app.api.v1.openapi_fields import BODY_FIELD_DESCRIPTIONS, INPUT_DESCRIPTIONS
from app.api.v1.openapi_reference import parameter_reference, request_body_reference
from app.core.api_routes import missing_field_message
from app.core.config import settings

API_TAGS = [
    {"name": "Markets", "description": "Country codes, market IDs, locales, and currencies."},
    {"name": "Customer authentication", "description": "Customer registration, verification, login, and sessions."},
    {"name": "Vendor authentication", "description": "Seller portal registration, verification, login, and recovery."},
    {"name": "Customer", "description": "Profile, addresses, preferences, consents, and privacy requests."},
    {"name": "Vendor", "description": "Country-specific onboarding, application details, and documents."},
    {"name": "Vendor review", "description": "Country operations review and decisions on seller applications."},
    {"name": "Vendor staff", "description": "Seller staff invitations and membership."},
    {"name": "Vendor store", "description": "Storefronts, payout destinations, and warehouses."},
    {"name": "Catalog", "description": "Categories, brands, products, variants, and seller offers."},
    {"name": "Products", "description": "Product lookup and multipart product creation."},
    {"name": "Search", "description": "Product discovery by barcode or image."},
    {"name": "Access", "description": "Role definitions, permissions, and scoped assignments."},
    {"name": "Admin authentication", "description": "Separate Super Admin and approved Country Admin sessions."},
    {"name": "Country Admin onboarding", "description": "Invite staff, submit evidence, and decide applications."},
    {"name": "Admin", "description": "Administrative overview and marketplace records."},
    {"name": "Health", "description": "Service and database status."},
    {"name": "Vectors", "description": "Image vector indexing, search, and diagnostics."},
]

_PARAMETER_OVERRIDES = {
    "/api/v1/access/assignments": {
        "cursor": "Last assignment UUID from the previous page. Omit for the first page.",
        "user_id": "Filter by account UUID. Supply `user_id`, `country_id`, or both.",
        "country_id": "Filter by market UUID. Supply `country_id`, `user_id`, or both.",
    },
    "/api/v1/products": {"limit": "Number of products to return, from 1 to 100."},
    "/api/v1/products/gtin/{gtin}": {"gtin": "The product’s 14-digit GTIN, including leading zeroes."},
    "/api/v1/search/barcode": {"code": "Raw barcode or GS1 Digital Link URL scanned from a product."},
    "/api/v1/vectors/search": {"limit": "Number of matching vectors to return, from 1 to 50."},
}
_COOKIE_NOTE = (
    "The browser sends the session cookies automatically. Send `X-CSRF-Token` "
    "and use an allowed request origin. The bearer token does not replace these values."
)
_ERROR_SCHEMA = {"$ref": "#/components/schemas/RequestErrorResponse"}
_JSON_ERRORS = {
    ("PATCH", "/api/v1/me"): {"400": "The identifier change could not be started."},
    ("POST", "/api/v1/me/identifier-change/confirm"): {"400": "The verification grant or candidate is invalid."},
    ("PUT", "/api/v1/me/preferences"): {"409": "Preferences changed. Reload the current version before retrying."},
    ("PATCH", "/api/v1/me/addresses/{address_id}"): {"409": "Reload the current address version before retrying."},
    ("DELETE", "/api/v1/me/addresses/{address_id}"): {"409": "Reload the current address version before retrying."},
    ("POST", "/api/v1/vendor/applications"): {
        "403": "Use a seller account, not a customer account, and select a market that accepts applications.",
        "409": "A vendor application already exists for the selected market.",
    },
    ("POST", "/api/v1/vendor/staff/invitations/{invitation_id}/accept"): {
        "403": "Sign in with the seller account that received the invitation.",
    },
    ("PATCH", "/api/v1/vendor/applications/{vendor_country_id}"): {"409": "Check the application status and version."},
    ("PUT", "/api/v1/vendor/applications/{vendor_country_id}/business-details"): {
        "409": "The application is not editable or the submitted version is stale.",
    },
    ("POST", "/api/v1/vendor/applications/{vendor_country_id}/submit"): {
        "409": "Check the application status and reload the active seller checklist before retrying.",
    },
    ("POST", "/api/v1/vendor/stores/activate"): {"409": "One or more store activation requirements are unmet."},
    ("POST", "/api/v1/catalog/offers/{offer_id}/publish"): {"409": "The offer is not eligible for publication."},
    ("POST", "/api/v1/access/assignments"): {"409": "The assignment conflicts with the current state."},
}


def configure_openapi(app: FastAPI) -> None:
    """Enrich Swagger while keeping FastAPI's generated schemas and cache."""
    generate = app.openapi
    def openapi() -> dict[str, Any]:
        """Return the documented API contract."""
        if app.openapi_schema is not None:
            return app.openapi_schema
        spec = generate()
        schemas = spec.get("components", {}).get("schemas", {})
        visited: set[str] = set()
        for path, methods in spec["paths"].items():
            for method, operation in methods.items():
                _describe_operation(method, path, operation, schemas, visited)
        return spec
    app.openapi = openapi


def _describe_operation(
    method: str, path: str, operation: dict[str, Any], schemas: dict[str, Any], visited: set[str],
) -> None:
    operation.setdefault("tags", ["Health"])
    parameters = operation.get("parameters", [])
    for parameter in parameters:
        _describe_parameter(path, parameter, schemas)
    if any(p["in"] == "cookie" for p in parameters):
        operation["description"] = f"{operation.get('description', '')}\n\n{_COOKIE_NOTE}".strip()
    body = operation.get("requestBody", {}).get("content", {})
    for media in body.values():
        _describe_body(media.get("schema", {}), schemas, visited)
    if reference := request_body_reference(body, schemas):
        operation["description"] = f"{operation.get('description', '')}\n\n{reference}".strip()
    for code, description in _JSON_ERRORS.get((method.upper(), path), {}).items():
        operation["responses"].setdefault(code, {"description": description})
    _describe_errors(path, operation, parameters, body, schemas)


def _describe_parameter(
    path: str, parameter: dict[str, Any], schemas: dict[str, Any],
) -> None:
    name = parameter["name"]
    if parameter["in"] == "cookie":
        csrf = settings.AUTH_CSRF_COOKIE_NAME
        if name in {csrf, f"{csrf}_vendor", f"{csrf}_staff", f"{csrf}_super_admin"}:
            description = "CSRF cookie sent by the browser. Required for this operation."
        else:
            description = "Refresh cookie sent by the browser."
            if path.endswith("/token/refresh"):
                description += " Required to refresh a session."
    else:
        description = _PARAMETER_OVERRIDES.get(path, {}).get(name) or INPUT_DESCRIPTIONS.get(name)
    if name == "X-CSRF-Token":
        parameter["required"] = True
        parameter["schema"] = {"type": "string"}
    notes = parameter.get("description") or description or ""
    reference = parameter_reference(parameter.get("schema", {}), schemas)
    parameter["description"] = f"{notes}\n\n{reference}".strip()


def _describe_body(
    schema: dict[str, Any], schemas: dict[str, Any], visited: set[str], model: str = "",
) -> None:
    if ref := schema.get("$ref"):
        model = ref.rsplit("/", 1)[-1]
        if model not in schemas or model in visited:
            return
        visited.add(model)
        _describe_body(schemas[model], schemas, visited, model)
        return
    for name, field in schema.get("properties", {}).items():
        description = BODY_FIELD_DESCRIPTIONS.get(model, {}).get(name) or INPUT_DESCRIPTIONS.get(name)
        if description:
            field.setdefault("description", description)
        _describe_body(field, schemas, visited)
    if "items" in schema:
        _describe_body(schema["items"], schemas, visited)
    for key in ("anyOf", "allOf", "oneOf"):
        for member in schema.get(key, []):
            _describe_body(member, schemas, visited)


def _describe_errors(
    path: str, operation: dict[str, Any], parameters: list[dict[str, Any]],
    body: dict[str, Any], schemas: dict[str, Any],
) -> None:
    responses = operation["responses"]
    security = operation.get("security", [])
    if security and all("SukiloBearer" in alternative for alternative in security):
        responses.setdefault("401", {"description": "Sign in and provide a valid bearer access token."})
    if any(p["in"] == "cookie" for p in parameters):
        responses.setdefault("403", {"description": "The request origin or CSRF token is invalid."})
        if path.endswith("/token/refresh"):
            responses.setdefault("401", {"description": "The refresh cookie is missing or no longer valid."})
    if "422" in responses and (parameters or body):
        location = _required_input(parameters, body, schemas)
        if location:
            example = {"detail": [{
                "loc": location, "msg": missing_field_message(location[-1]), "type": "missing",
            }]}
            responses["422"]["content"]["application/json"]["example"] = example
    elif path.startswith("/api/v1/"):
        responses.pop("422", None)
    for code, response in responses.items():
        if code.startswith(("4", "5")):
            content = response.setdefault("content", {}).setdefault("application/json", {})
            content.setdefault("schema", _ERROR_SCHEMA)


def _required_input(
    parameters: list[dict[str, Any]], body: dict[str, Any], schemas: dict[str, Any],
) -> list[str] | None:
    for media in body.values():
        schema = media.get("schema", {})
        if ref := schema.get("$ref"):
            schema = schemas.get(ref.rsplit("/", 1)[-1], {})
        if required := schema.get("required"):
            return ["body", required[0]]
    for parameter in parameters:
        if parameter["in"] in {"query", "header"} and parameter.get("required"):
            if parameter["name"] != "X-CSRF-Token":
                return [parameter["in"], parameter["name"]]
    return None
