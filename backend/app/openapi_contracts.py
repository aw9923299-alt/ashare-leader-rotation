"""Publish Phase 24 independently of the historical live OpenAPI document."""

from functools import cache

PHASE24_PREFIX = "/api/v1/data-center/phase24/"


def phase23_contract(spec):
    schemas = spec["components"]["schemas"]
    return spec | {
        "paths": {k: v for k, v in spec["paths"].items() if not k.startswith(PHASE24_PREFIX)},
        "components": spec["components"] | {
            "schemas": {k: v for k, v in schemas.items() if not k.startswith("Phase24")},
        },
    }


def phase24_contract(spec):
    paths = {k: v for k, v in spec["paths"].items() if k.startswith(PHASE24_PREFIX)}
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
    return dict(openapi=spec["openapi"], info={"title": "Phase 24 Data Center", "version": "24.0"}, paths=paths,
                components={"schemas": {name: value for name, value in source.items() if name in selected}})


def install_openapi_contracts(app):
    full = app.openapi

    @cache
    def historical():
        return phase23_contract(full())

    @cache
    def phase24():
        return phase24_contract(full())

    app.openapi = historical
    app.state.phase24_openapi = phase24
    app.add_api_route(PHASE24_PREFIX + "openapi.json", phase24, include_in_schema=False)
