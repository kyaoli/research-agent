import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource


@pytest.fixture(scope="module")
def validators():
    directory = Path(__file__).resolve().parents[2] / "packages" / "contracts"
    schemas = [json.loads(path.read_text(encoding="utf-8")) for path in directory.glob("*.schema.json")]
    for schema in schemas:
        Draft202012Validator.check_schema(schema)
    registry = Registry().with_resources((schema["$id"], Resource.from_contents(schema)) for schema in schemas)
    return {
        schema["title"]: Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())
        for schema in schemas
    }
