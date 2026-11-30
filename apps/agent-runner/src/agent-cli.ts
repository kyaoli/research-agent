import { parseAgentInput, runWorkbenchAgent } from "./agent.ts";
import { readJsonInput, readModelConfig, readRunnerEnvironment } from "./config.ts";

async function main() {
  const controller = new AbortController();
  const stop = () => controller.abort();
  process.on("SIGINT", stop);
  process.on("SIGTERM", stop);
  try {
    const config = readModelConfig(await readRunnerEnvironment());
    const input = parseAgentInput(await readJsonInput(768 * 1024));
    process.env.OPENAI_LOG = "off";
    const result = await runWorkbenchAgent(
      config, input, (event) => process.stdout.write(JSON.stringify(event) + "\n"), controller.signal,
    );
    process.exitCode = result.status === "completed" ? 0 : result.status === "cancelled" ? 130 : 1;
  } finally {
    process.removeListener("SIGINT", stop);
    process.removeListener("SIGTERM", stop);
  }
}

main().catch(() => {
  // Parsing errors can contain the credential sent over stdin.
  process.stderr.write("The research runner could not start.\n");
  process.exitCode = 1;
});
