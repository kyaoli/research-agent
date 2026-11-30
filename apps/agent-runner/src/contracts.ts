export interface SearchRequest {
  query: string;
  document_ids: string[];
  limit: number;
}

export interface Evidence {
  evidence_id: string;
  source_id: string;
  snapshot_id: string;
  document_id: string;
  title: string;
  text: string;
  retrieval_text: string;
  locators: {
    page_number?: number;
    bbox?: { l: number; t: number; r: number; b: number };
    coord_origin?: string;
    section?: string;
    paragraph?: number;
  }[];
  score?: number;
}

export interface SearchResult {
  schema_version: "1";
  query: string;
  results: Evidence[];
  truncated: boolean;
}

export type CpaModel = "gpt-6-luna" | "gpt-6.1-sol";
export type DeepSeekModel = "deepseek-flash" | "deepseek-v4-pro";
export type ResearchModel = CpaModel | DeepSeekModel;

export interface Usage {
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
  cache_read_tokens: number | null;
  cache_write_tokens: number | null;
}

type Status = "ok" | "error" | "cancelled";

interface Attempt {
  model: ResearchModel;
  attempt: number;
}

interface ToolCall {
  tool_name: string;
  tool_call_id: string;
}

export interface RunAnswer {
  answer: string;
  evidence_ids: string[];
  model_attempts: number;
  completion?: "complete" | "partial";
}

export interface RunFailure {
  code: string;
  message: string;
  model_attempts: number;
}

export interface EventData {
  "model.started": Attempt;
  "model.completed": Attempt & {
    status: Status;
    http_status: number | null;
    stop_reason: string | null;
    usage: Usage | null;
    error_code: string | null;
  };
  "tool.started": ToolCall & { args: SearchRequest | null };
  "tool.completed": ToolCall & {
    status: Status;
    error_code: string | null;
    evidence_ids: string[];
  };
  "text.delta": { delta: string };
  "run.completed": RunAnswer;
  "run.failed": RunFailure;
  "run.cancelled": RunFailure;
}

export type RunEvent = {
  [Type in keyof EventData]: {
    schema_version: "1";
    run_id: string;
    seq: number;
    timestamp: string;
    type: Type;
    data: EventData[Type];
  }
}[keyof EventData];

export type RunResult =
  | ({ status: "completed"; run_id: string } & RunAnswer)
  | ({ status: "failed" | "cancelled"; run_id: string } & RunFailure);
