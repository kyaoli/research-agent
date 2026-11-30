import { Type } from "typebox";
import { Value } from "typebox/value";
import type { SearchRequest, SearchResult } from "./contracts.ts";
import { RunError } from "./errors.ts";

export const searchParameters = Type.Object({
  query: Type.String({ minLength: 1, maxLength: 500 }),
  document_ids: Type.Array(Type.String({ minLength: 1, maxLength: 128 }), { maxItems: 20 }),
  limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 8, default: 5 })),
}, { additionalProperties: false });

export function parseSearchRequest(input: unknown): SearchRequest {
  if (!Value.Check(searchParameters, input) || !input.query.trim()
    || input.document_ids.some((id) => !id.trim())) {
    throw new RunError("INVALID_TOOL_ARGUMENTS", "Use a query, an array of document IDs, and a limit from 1 to 8.");
  }

  return {
    query: input.query.trim(),
    document_ids: input.document_ids,
    limit: input.limit ?? 5,
  };
}

const locator = Type.Object({
  page_number: Type.Optional(Type.Integer({ minimum: 1 })),
  bbox: Type.Optional(Type.Object({ l: Type.Number(), t: Type.Number(), r: Type.Number(), b: Type.Number() })),
  coord_origin: Type.Optional(Type.String()),
  section: Type.Optional(Type.String()),
  paragraph: Type.Optional(Type.Integer({ minimum: 1 })),
});

const searchResponse = Type.Object({
  schema_version: Type.Literal("1"),
  query: Type.String(),
  results: Type.Array(Type.Object({
    evidence_id: Type.String({ minLength: 1 }),
    source_id: Type.String({ minLength: 1 }),
    snapshot_id: Type.String({ minLength: 1 }),
    document_id: Type.String({ minLength: 1 }),
    title: Type.String(),
    text: Type.String(),
    retrieval_text: Type.String(),
    locators: Type.Array(locator),
    score: Type.Optional(Type.Number()),
  }), { maxItems: 8 }),
  truncated: Type.Boolean(),
});

export function httpUrl(value: string, name: string): URL {
  let parsed: URL;
  try {
    parsed = new URL(value);
  } catch {
    throw new Error(`${name} must be an HTTP base URL.`);
  }
  if (!["http:", "https:"].includes(parsed.protocol)
    || parsed.username || parsed.password || parsed.search || parsed.hash) {
    throw new Error(`${name} must be an HTTP base URL without credentials, a query, or a fragment.`);
  }
  return parsed;
}

export interface SearchClient {
  apiUrl: string;
  serviceToken: string;
  fetch?: typeof fetch;
}

export function createSearchDocuments(client: SearchClient) {
  const url = new URL("/internal/capabilities/search_documents", httpUrl(client.apiUrl, "RESEARCH_API_URL"));
  if (!client.serviceToken.trim()) {
    throw new Error("RESEARCH_SERVICE_TOKEN is required.");
  }
  const fetch = client.fetch ?? globalThis.fetch;

  return async (request: SearchRequest, deadline: number, signal: AbortSignal): Promise<SearchResult> => {
    try {
      signal.throwIfAborted();
      const response = await fetch(url, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          authorization: `Bearer ${client.serviceToken}`,
          "x-research-deadline-ms": String(deadline),
        },
        body: JSON.stringify(request),
        signal,
        redirect: "error",
      });
      if (!response.ok) {
        await response.body?.cancel();
        throw new RunError(
          response.status === 408 ? "TOOL_TIMEOUT" : `TOOL_HTTP_${response.status}`,
          `Document search returned HTTP ${response.status}.`,
        );
      }

      const payload: unknown = await response.json().catch(() => undefined);
      signal.throwIfAborted();
      if (!Value.Check(searchResponse, payload) || payload.results.length > request.limit) {
        throw new RunError("TOOL_INVALID_RESPONSE", "Document search returned an invalid response.");
      }
      return payload;
    } catch (error) {
      if (signal.aborted || error instanceof RunError) {
        throw error;
      }
      throw new RunError("TOOL_UNAVAILABLE", "Document search could not be reached.");
    }
  };
}
