"""Serve the branded Swagger reference without exposing it in OpenAPI."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.openapi.docs import (
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

_ASSETS_PATH = "/docs/assets"
_ASSETS_DIR = Path(__file__).resolve().parents[1] / "static" / "docs"


def configure_swagger(app: FastAPI) -> None:
    """Keep /docs and its assets available behind a proxy root path."""
    app.mount(_ASSETS_PATH, StaticFiles(directory=_ASSETS_DIR), name="swagger-assets")
    @app.get("/docs", include_in_schema=False)
    def swagger_reference(request: Request) -> HTMLResponse:
        """Render the local Swagger API reference."""
        root = request.scope.get("root_path", "").rstrip("/")
        oauth_redirect = app.swagger_ui_oauth2_redirect_url
        assets = f"{root}{_ASSETS_PATH}"
        return get_swagger_ui_html(
            openapi_url=f"{root}{app.openapi_url}",
            title=f"{app.title} | API Reference",
            swagger_css_url=f"{assets}/swagger.css",
            swagger_favicon_url=f"{assets}/favicon.svg",
            oauth2_redirect_url=f"{root}{oauth_redirect}" if oauth_redirect else None,
            init_oauth=app.swagger_ui_init_oauth,
            swagger_ui_parameters=app.swagger_ui_parameters,
        )
    if redirect := app.swagger_ui_oauth2_redirect_url:
        app.add_api_route(
            redirect,
            get_swagger_ui_oauth2_redirect_html,
            include_in_schema=False,
        )
