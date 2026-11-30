"""The document search contract shared by callers of the Python business layer."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints


Identifier = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=128)]


def _trim_query(value: str) -> str:
    query = value.strip()
    if not query:
        raise ValueError("query must contain non-whitespace characters")
    return query


Query = Annotated[
    str, StringConstraints(strict=True, min_length=1, max_length=500), AfterValidator(_trim_query)
]
Title = Annotated[str, StringConstraints(min_length=1, max_length=256)]
EvidenceText = Annotated[str, StringConstraints(min_length=1, max_length=2000)]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class BoundingBox(ContractModel):
    l: FiniteFloat
    t: FiniteFloat
    r: FiniteFloat
    b: FiniteFloat


class Locator(ContractModel):
    page_number: Annotated[int, Field(ge=1)] | None = None
    bbox: BoundingBox | None = None
    coord_origin: Annotated[str, StringConstraints(min_length=1, max_length=40)] | None = None
    section: Title | None = None
    paragraph: Annotated[int, Field(ge=1)] | None = None


class Evidence(ContractModel):
    evidence_id: Identifier
    source_id: Identifier
    snapshot_id: Identifier
    document_id: Identifier
    title: Title
    text: EvidenceText
    retrieval_text: EvidenceText
    locators: list[Locator] = Field(max_length=16)
    score: Annotated[FiniteFloat, Field(ge=-1, le=1)] | None = None


class SearchRequest(ContractModel):
    query: Query
    document_ids: list[Identifier] = Field(max_length=20)
    limit: int = Field(default=5, ge=1, le=8)


class SearchResult(ContractModel):
    schema_version: Literal["1"] = "1"
    query: Query
    results: list[Evidence] = Field(max_length=8)
    truncated: bool


class SourceReadRequest(ContractModel):
    cursor: int | None = Field(default=None, ge=0, le=2**31 - 1)
    limit: int = Field(default=3, ge=1, le=5)
    query: Query | None = None
