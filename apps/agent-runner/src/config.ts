import { readFile } from "node:fs/promises";
import { parseEnv } from "node:util";
import type { ModelConfig } from "./model.ts";

export async function readRunnerEnvironment() {
  let fileEnv: NodeJS.Dict<string> = {};
  try {
    fileEnv = parseEnv(await readFile(new URL("../../../.env", import.meta.url), "utf8"));
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
      throw new Error("Could not load the project root .env.");
    }
  }
  return (name: string) => (process.env[name] ?? fileEnv[name] ?? "").trim();
}

export function readModelConfig(get: (name: string) => string, defaultProvider: "deepseek" | "cpa" = "deepseek"): ModelConfig {
  const provider = get("RESEARCH_MODEL_PROVIDER") || defaultProvider;
  const configured = get("RESEARCH_MODEL");
  if (provider === "deepseek") {
    const model = configured || "deepseek-flash";
    if (model !== "deepseek-flash" && model !== "deepseek-v4-pro") {
      throw new Error("RESEARCH_MODEL must be deepseek-flash or deepseek-v4-pro for DeepSeek.");
    }
    return {
      provider, model, baseUrl: get("DEEPSEEK_BASE_URL") || "https://api.deepseek.com",
      apiKey: get("DEEPSEEK_API_KEY"),
    };
  }
  if (provider === "cpa") {
    const model = configured || "gpt-6-luna";
    if (model !== "gpt-6-luna" && model !== "gpt-6.1-sol") {
      throw new Error("RESEARCH_MODEL must be gpt-6-luna or gpt-6.1-sol for CPA.");
    }
    return { provider, model, baseUrl: get("CPA_BASE_URL"), apiKey: get("CPA_API_KEY") };
  }
  throw new Error("RESEARCH_MODEL_PROVIDER must be deepseek or cpa.");
}

export async function readJsonInput(byteLimit: number): Promise<unknown> {
  let bytes = 0;
  const chunks: Buffer[] = [];
  for await (const chunk of process.stdin) {
    const buffer = Buffer.from(chunk);
    bytes += buffer.length;
    if (bytes > byteLimit) {
      throw new Error("Input exceeds the byte limit.");
    }
    chunks.push(buffer);
  }
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}
