"""Document parsing and retrieval for the research application."""

from .contracts import BoundingBox, Evidence, Locator, SearchRequest, SearchResult
from .documents import parse_document
from .library import Document, DocumentReadResult, KnowledgeBase, Library, LibraryError, LibrarySearchResult
from .search import BgeSmallZhEmbedder, LocalDocumentSearch, TextEmbedder
from .web_provider import DeepSeekWebProvider, WebError
from .web_research import WebCandidate, WebEvidence, WebReadResult, WebResearch, WebScope, WebSearchResult

__all__ = [
    "BgeSmallZhEmbedder",
    "BoundingBox",
    "DeepSeekWebProvider",
    "Document",
    "DocumentReadResult",
    "Evidence",
    "KnowledgeBase",
    "Library",
    "LibraryError",
    "LibrarySearchResult",
    "LocalDocumentSearch",
    "Locator",
    "SearchRequest",
    "SearchResult",
    "TextEmbedder",
    "WebCandidate",
    "WebError",
    "WebEvidence",
    "WebReadResult",
    "WebResearch",
    "WebScope",
    "WebSearchResult",
    "parse_document",
]
