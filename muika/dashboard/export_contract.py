"""从公开资源声明导出 OpenAPI 与可搜索索引。"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import TypeAdapter

from .contract import (
    ERROR_CODES,
    INSTANCE_HEADER,
    REQUEST_HEADERS,
    Empty,
    ErrorView,
)
from .registry import dashboard_operations

OUTPUT = Path(__file__).resolve().parents[2] / "webui/api"


def contract() -> dict:
    """生成 OpenAPI 文档。"""
    entries = dashboard_operations().entries.values()
    inputs = {model for op in entries for model in (op.params, op.body) if model is not Empty}
    adapters: list[tuple[str, Literal["validation", "serialization"], TypeAdapter[Any]]] = [
        (model.__name__, "validation", TypeAdapter(model)) for model in sorted(inputs, key=lambda m: m.__name__)
    ]
    adapters.extend(
        (op.id, "serialization", op.public_response)
        for op in entries
        if op.public_response is not None and not op.binary
    )
    adapters.append(("ErrorView", "serialization", TypeAdapter(ErrorView)))
    schemas, definitions = TypeAdapter.json_schemas(adapters, ref_template="#/components/schemas/{model}")
    components = definitions.get("$defs", {})
    paths: dict = {}

    for op in entries:
        params = []
        required_path = op.path_keys
        if op.params is not Empty:
            fields = op.params.model_json_schema(ref_template="#/components/schemas/{model}")
            for key, schema in fields.get("properties", {}).items():
                location = "path" if key in required_path else "query"
                params.append(
                    {
                        "name": key,
                        "in": location,
                        "required": key in required_path or key in fields.get("required", []),
                        "schema": schema,
                    }
                )
        if required_path != {p["name"] for p in params if p["in"] == "path"}:
            raise ValueError(f"Missing path parameter model for {op.id}")
        for name, enabled in zip(REQUEST_HEADERS, (op.versioned, op.idempotent), strict=True):
            if enabled:
                params.append({"name": name, "in": "header", "required": True, "schema": {"type": "string"}})
        if op.needs_instance_header:
            params.append({"name": INSTANCE_HEADER, "in": "header", "required": True, "schema": {"type": "string"}})
        success: dict = {"description": "Success"}
        output = schemas.get((op.id, "serialization"))
        if op.binary:
            success["content"] = {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}
        elif output is not None:
            success["content"] = {"application/json": {"schema": output}}
        success["headers"] = {"ETag": {"schema": {"type": "string"}}}
        if op.needs_instance_header:
            success["headers"][INSTANCE_HEADER] = {"schema": {"type": "string"}}
        error_headers = {405: "Allow", 429: "Retry-After"}
        operation: dict = {
            "operationId": op.id,
            "parameters": params,
            "responses": {
                str(op.status): success,
                **{
                    str(status): {
                        "description": "Operation error",
                        **(
                            {"headers": {error_headers[status]: {"schema": {"type": "string"}}}}
                            if status in error_headers
                            else {}
                        ),
                        "content": {
                            "application/json": {"schema": schemas["ErrorView", "serialization"]},
                        },
                    }
                    for status in op.errors
                },
            },
        }
        if op.body is not Empty:
            operation["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {"schema": schemas[op.body.__name__, "validation"]},
                },
            }
        paths.setdefault(op.path, {})[op.method.lower()] = operation
    schema = {
        "openapi": "3.1.0",
        "info": {"title": "MAS WebUI", "version": "1.0.0"},
        "x-error-codes": ERROR_CODES,
        "paths": paths,
        "components": {"schemas": components},
    }
    for ref in re.findall(r"#/components/schemas/([\w.-]+)", json.dumps(schema)):
        if ref not in components:
            raise ValueError(f"Unresolved model reference: {ref}")
    return schema


def main() -> None:
    """写入生成产物，或校验它与声明一致。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    schema = contract()
    target = OUTPUT / "openapi.json"
    content = json.dumps(schema, ensure_ascii=False, indent=2) + "\n"
    if args.check:
        if not target.is_file() or target.read_text(encoding="utf-8") != content:
            parser.exit(1, f"Outdated WebUI contract: {target}\n")
        return
    OUTPUT.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
