import { setTimeout as sleep } from "node:timers/promises";
import type { StreamFn } from "@earendil-works/pi-agent-core";
import {
  createAssistantMessageEventStream,
  type AssistantMessage,
  type Model,
} from "@earendil-works/pi-ai";
import { stream } from "@earendil-works/pi-ai/api/openai-completions";
import type { CpaModel, DeepSeekModel, EventData, Usage } from "./contracts.ts";
import { RunError, TIMED_OUT } from "./errors.ts";
import { httpUrl } from "./search.ts";

export const CONTEXT_WINDOW = 32_768;
export const MAX_OUTPUT_TOKENS = 2_048;
const MAX_INPUT_BYTES = 24_000;

interface ModelTransport {
  baseUrl: string;
  apiKey: string;
  fetch?: typeof fetch;
}

export type ModelConfig = ModelTransport & (
  { provider?: "cpa"; model: CpaModel } | { provider: "deepseek"; model: DeepSeekModel }
);

export function providerModel(config: ModelConfig): Model<"openai-completions"> {
  const deepseek = config.provider === "deepseek";
  const provider = deepseek ? "DEEPSEEK" : "CPA";
  if (!config.apiKey.trim()) {
    throw new Error(`${provider}_API_KEY is required.`);
  }
  const base = httpUrl(config.baseUrl, `${provider}_BASE_URL`);
  return {
    id: config.model,
    name: config.model,
    provider: deepseek ? "deepseek" : "research-cpa",
    api: "openai-completions",
    baseUrl: base.href.replace(/\/$/, ""),
    input: ["text"],
    reasoning: !deepseek,
    contextWindow: CONTEXT_WINDOW,
    maxTokens: MAX_OUTPUT_TOKENS,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    compat: {
      supportsStore: false,
      supportsDeveloperRole: false,
      supportsStrictMode: false,
      supportsUsageInStreaming: true,
      maxTokensField: deepseek ? "max_tokens" : "max_completion_tokens",
      requiresReasoningContentOnAssistantMessages: false,
    },
  };
}

function reportedUsage(message?: AssistantMessage): Usage | null {
  // Pi initializes missing fields to zero; those are indistinguishable from
  // an actual zero in its normalized message.
  const usage = message?.usage;
  const known = (value: number) => Number.isSafeInteger(value) && value > 0 ? value : null;
  return usage?.totalTokens ? {
    input_tokens: known(usage.input),
    output_tokens: known(usage.output),
    total_tokens: known(usage.totalTokens),
    cache_read_tokens: known(usage.cacheRead),
    cache_write_tokens: known(usage.cacheWrite),
  } : null;
}

function failureMessage(model: Model<"openai-completions">, error: RunError, aborted: boolean): AssistantMessage {
  return {
    role: "assistant",
    content: [],
    model: model.id,
    provider: model.provider,
    api: model.api,
    usage: {
      input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
    },
    stopReason: aborted ? "aborted" : "error",
    errorMessage: error.code,
    timestamp: Date.now(),
  };
}

const retryableStatus = (status: number) => [408, 409, 429].includes(status) || status >= 500;

function retryDelay(headers: Headers): number {
  const millis = headers.get("retry-after-ms");
  if (millis !== null && Number.isFinite(Number(millis))) {
    return Math.max(0, Number(millis));
  }
  const retryAfter = headers.get("retry-after");
  if (retryAfter !== null) {
    const seconds = Number(retryAfter);
    const ms = Number.isFinite(seconds) ? seconds * 1_000 : Date.parse(retryAfter) - Date.now();
    if (Number.isFinite(ms)) {
      return Math.max(0, ms);
    }
  }
  return 250;
}

export function createModelStream(
  config: ModelConfig,
  model: Model<"openai-completions">,
  deadline: number,
  signal: AbortSignal,
  maxAttempts: number,
  emit: <Type extends "model.started" | "model.completed">(type: Type, data: EventData[Type]) => void,
  { allowRetry = true, maxInputBytes = MAX_INPUT_BYTES, maxOutputTokens = MAX_OUTPUT_TOKENS, acquirePermit }: {
    allowRetry?: boolean; maxInputBytes?: number; maxOutputTokens?: number; acquirePermit?: (signal: AbortSignal) => Promise<void>;
  } = {},
) {
  let attempts = 0;
  let failure: RunError | undefined;
  const fetch = config.fetch ?? globalThis.fetch;

  const streamFn: StreamFn = (_model, context) => {
    const output = createAssistantMessageEventStream();

    void (async () => {
      let retryUsed = false;
      while (true) {
        let attempt: number | undefined;
        let status: number | null = null;
        let mayRetry = false;
        let delay = 250;
        let startedStreaming = false;
        let final: AssistantMessage | undefined;
        let providerStopReason: string | null = null;
        let error: RunError | undefined;
        try {
          signal.throwIfAborted();
          if (Date.now() >= deadline) {
            throw TIMED_OUT;
          }
          if (attempts >= maxAttempts) {
            throw new RunError("MODEL_ATTEMPTS_EXHAUSTED", "The model attempt limit was reached.");
          }
          const rawArgs = new Map<number, string>();
          const provider = stream(model, context, {
            apiKey: config.apiKey,
            maxRetries: 0,
            maxTokens: maxOutputTokens,
            signal,
            cacheRetention: "none",
            reasoningEffort: config.provider === "deepseek" ? undefined : "low",
            headers: { "OpenAI-Organization": null, "OpenAI-Project": null },
            onPayload: (payload) => {
              let request = payload;
              if (config.provider === "deepseek") {
                const { tools, ...body } = payload as Record<string, unknown>;
                request = {
                  ...body, ...(Array.isArray(tools) && tools.length ? { tools } : {}),
                  thinking: { type: "disabled" },
                };
              } else if (context.tools?.length) {
                request = { ...(payload as object), parallel_tool_calls: false };
              }
              if (Buffer.byteLength(JSON.stringify(request)) > maxInputBytes) {
                error = new RunError("MODEL_INPUT_LIMIT", "The model request exceeded the runner input size limit.");
                throw error;
              }
              return request;
            },
            fetch: async (input, init) => {
              signal.throwIfAborted();
              if (Date.now() >= deadline) {
                error = TIMED_OUT;
                throw error;
              }
              if (attempts >= maxAttempts) {
                error = new RunError("MODEL_ATTEMPTS_EXHAUSTED", "The model attempt limit was reached.");
                throw error;
              }
              if (acquirePermit) {
                try {
                  await acquirePermit(signal);
                  signal.throwIfAborted();
                  if (Date.now() >= deadline) throw TIMED_OUT;
                } catch (caught) {
                  error = caught instanceof RunError ? caught : new RunError("MODEL_PERMIT_UNAVAILABLE", "The model request could not be authorized.");
                  throw error;
                }
              }
              attempt = ++attempts;
              emit("model.started", { model: config.model, attempt });
              try {
                signal.throwIfAborted();
                const response = await fetch(input, { ...init, signal, redirect: "error" });
                status = response.status;
                mayRetry = retryableStatus(status) && response.headers.get("x-should-retry") !== "false";
                delay = mayRetry ? retryDelay(response.headers) : delay;
                return response;
              } catch (caught) {
                mayRetry = !signal.aborted;
                if (mayRetry) {
                  error = new RunError("MODEL_TRANSPORT_FAILED", "The model service connection failed before a response.");
                  throw error;
                }
                throw caught;
              }
            },
          });

          for await (const event of provider) {
            if (event.type === "error" || event.type === "done") {
              final = await provider.result();
              providerStopReason = final.stopReason;
              break;
            }
            startedStreaming ||= event.type === "start";
            if (event.type === "toolcall_delta") {
              rawArgs.set(event.contentIndex, (rawArgs.get(event.contentIndex) ?? "") + event.delta);
            }
            if (event.type === "toolcall_end") {
              // Pi tolerates partial JSON while streaming. Only pass complete
              // JSON to tool validation after the provider ends the call.
              try {
                const args: unknown = JSON.parse(rawArgs.get(event.contentIndex) ?? "");
                event.toolCall.arguments = args && typeof args === "object" && !Array.isArray(args) ? args as Record<string, unknown> : {};
              } catch {
                event.toolCall.arguments = {};
              }
            }
            output.push(event);
          }

          if (signal.aborted) {
            throw signal.reason;
          }
          if (error) {
            throw error;
          }
          if (!final || final.stopReason === "error" || final.stopReason === "aborted") {
            throw new RunError("MODEL_REQUEST_FAILED", status && status >= 400
              ? `The model provider returned HTTP ${status}.`
              : "The model provider did not complete its stream.");
          }
          if (!final.content.some((block) => block.type === "toolCall"
            || (block.type === "text" && block.text.trim()))) {
            throw new RunError("EMPTY_MODEL_RESPONSE", "The model returned no answer or tool call.");
          }
        } catch (caught) {
          error = signal.aborted && signal.reason instanceof RunError ? signal.reason
            : caught instanceof RunError ? caught
              : new RunError("MODEL_REQUEST_FAILED", "The model provider did not complete its stream.");
        }

        if (attempt !== undefined) {
          emit("model.completed", {
            model: config.model,
            attempt,
            status: signal.aborted && signal.reason !== TIMED_OUT ? "cancelled" : error ? "error" : "ok",
            http_status: status,
            stop_reason: providerStopReason,
            usage: reportedUsage(final),
            error_code: error?.code ?? null,
          });
        }
        if (allowRetry && error && mayRetry && !startedStreaming && !retryUsed && !signal.aborted) {
          if (attempts >= maxAttempts) {
            error = new RunError("MODEL_ATTEMPTS_EXHAUSTED", "The model attempt limit was reached.");
          } else if (delay < deadline - Date.now()) {
            retryUsed = true;
            await sleep(delay, undefined, { signal }).catch(() => undefined);
            continue;
          }
        }

        if (error || !final) {
          failure = error ?? new RunError("MODEL_REQUEST_FAILED", "The model provider did not complete its stream.");
          const message = failureMessage(model, failure, signal.aborted);
          output.push({ type: "error", reason: signal.aborted ? "aborted" : "error", error: message });
        } else {
          const reason = final.stopReason === "length" || final.stopReason === "toolUse" ? final.stopReason : "stop";
          output.push({ type: "done", reason, message: final });
        }
        return;
      }
    })().catch(() => {
      failure = new RunError("RUN_FAILED", "The runner could not finish the model request.");
      output.push({ type: "error", reason: "error", error: failureMessage(model, failure, false) });
    });

    return output;
  };

  return { streamFn, attempts: () => attempts, failure: () => failure };
}
