import { parseArgs } from "node:util";
import { readModelConfig, readRunnerEnvironment } from "./config.ts";
import { runResearch } from "./runner.ts";

const HELP = `Usage: npm run --silent --prefix apps/agent-runner start -- --query "QUESTION" [options]

  --api-url URL          Research API base URL (defaults to RESEARCH_API_URL)
  --deadline-ms MS       Run deadline in milliseconds (default 120000)
  --max-attempts COUNT   Total model HTTP attempts, including retries (default 4)
  --json                 Stream schema-versioned JSON Lines to stdout
  --help                 Print usage
`;

async function main() {
  const { values: args } = parseArgs({
    options: {
      query: { type: "string" },
      "api-url": { type: "string" },
      "deadline-ms": { type: "string" },
      "max-attempts": { type: "string" },
      json: { type: "boolean" },
      help: { type: "boolean" },
    },
  });
  if (args.help) {
    process.stdout.write(HELP);
    return;
  }
  if (!args.query) {
    throw new Error("--query is required. Use --help for usage.");
  }
  const get = await readRunnerEnvironment();
  const controller = new AbortController();
  let signal: NodeJS.Signals | undefined;
  const stop = (name: NodeJS.Signals) => {
    signal = name;
    controller.abort();
  };
  process.on("SIGINT", stop);
  process.on("SIGTERM", stop);
  // The provider SDK can log request and response bodies at debug level.
  process.env.OPENAI_LOG = "off";
  try {
    const result = await runResearch({
      model: readModelConfig(get, "cpa"),
      search: { apiUrl: args["api-url"] ?? get("RESEARCH_API_URL"), serviceToken: get("RESEARCH_SERVICE_TOKEN") },
    }, {
      query: args.query,
      deadlineMs: args["deadline-ms"] === undefined ? undefined : Number(args["deadline-ms"]),
      maxAttempts: args["max-attempts"] === undefined ? undefined : Number(args["max-attempts"]),
      signal: controller.signal,
      onEvent: (event) => {
        if (args.json) {
          process.stdout.write(JSON.stringify(event) + "\n");
        } else if (event.type === "text.delta") {
          process.stdout.write(event.data.delta);
        }
      },
    });
    if (!args.json) {
      process.stdout.write("\n");
      if (result.status !== "completed") {
        process.stderr.write(`${result.code} ${result.message}\n`);
      }
    }
    if (result.status !== "completed") {
      process.exitCode = result.status === "cancelled" ? signal === "SIGTERM" ? 143 : 130 : 1;
    }
  } finally {
    process.removeListener("SIGINT", stop);
    process.removeListener("SIGTERM", stop);
  }
}

main().catch((error: unknown) => {
  process.stderr.write(error instanceof Error ? error.message + "\n" : "Runner startup failed.\n");
  process.exitCode = 1;
});
