"""Publish isolated phase contracts alongside the historical live OpenAPI document."""

from copy import deepcopy
from functools import cache

PHASE24_PREFIX = "/api/v1/data-center/phase24/"
PHASE26_PREFIX = "/api/v1/paper/"
CATALOG_OVERVIEW = "/api/v1/data-center/overview"


def phase23_contract(spec):
    schemas = {
        name: schema for name, schema in spec["components"]["schemas"].items()
        if not name.startswith(("Phase24", "Phase26", "Paper"))
    }
    # Catalog health additions are documented by the separate overview contract.
    overview = deepcopy(schemas["DataCenterOverview"])
    properties = overview["properties"]
    for field in ("lake_coverage", "lake_last_success_at", "lake_diagnostic"):
        del properties[field]
    for status in ("busy", "degraded"):
        properties["lake_status"]["enum"].remove(status)
    schemas["DataCenterOverview"] = overview
    return spec | {
        "paths": {k: v for k, v in spec["paths"].items() if not k.startswith((PHASE24_PREFIX, PHASE26_PREFIX))},
        "components": spec["components"] | {"schemas": schemas},
    }


def phase24_contract(spec):
    return incremental_contract(spec, PHASE24_PREFIX, "Phase 24 Data Center", "24.0")


def incremental_contract(spec, prefix, title, version):
    paths = {k: v for k, v in spec["paths"].items() if k.startswith(prefix)}
    source = spec["components"]["schemas"]
    selected = set()

    def visit(value):
        if isinstance(value, dict):
            ref = value.get("$ref", "")
            if ref.startswith("#/components/schemas/"):
                name = ref.rsplit("/", 1)[-1]
                if name not in selected:
                    selected.add(name)
                    visit(source[name])
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(paths)
    return dict(openapi=spec["openapi"], info={"title": title, "version": version}, paths=paths,
                components={"schemas": {name: value for name, value in source.items() if name in selected}})


def install_openapi_contracts(app):
    full = app.openapi

    @cache
    def historical():
        return phase23_contract(full())

    @cache
    def phase24():
        return phase24_contract(full())

    @cache
    def phase26():
        return incremental_contract(full(), PHASE26_PREFIX, "Phase 26 Paper Trading", "26.0")

    app.openapi = historical
    app.state.phase24_openapi = phase24
    app.add_api_route(PHASE24_PREFIX + "openapi.json", phase24, include_in_schema=False)
    app.state.phase26_openapi = phase26
    app.add_api_route(PHASE26_PREFIX + "openapi.json", phase26, include_in_schema=False)

    @cache
    def catalog_overview():
        return incremental_contract(full(), CATALOG_OVERVIEW, "Data Center Overview", "26.0")

    app.state.catalog_overview_openapi = catalog_overview
    app.add_api_route("/api/v1/data-center/openapi.json", catalog_overview, include_in_schema=False)
