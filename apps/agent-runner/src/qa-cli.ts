import { readJsonInput, readModelConfig, readRunnerEnvironment } from "./config.ts";
import { answerQuestion, parseQuestion } from "./qa.ts";

async function main() {
  const controller = new AbortController();
  const stop = () => controller.abort();
  process.on("SIGINT", stop);
  process.on("SIGTERM", stop);
  try {
    const config = readModelConfig(await readRunnerEnvironment(), "cpa");
    const input = parseQuestion(await readJsonInput(16_000));
    process.env.OPENAI_LOG = "off";
    const result = await answerQuestion(
      config,
      input,
      (event) => process.stdout.write(JSON.stringify(event) + "\n"),
      controller.signal,
    );
    process.exitCode = result.status === "completed" ? 0 : result.status === "cancelled" ? 130 : 1;
  } finally {
    process.removeListener("SIGINT", stop);
    process.removeListener("SIGTERM", stop);
  }
}

main().catch(() => {
  // The exception from JSON parsing can contain a copy of the document.
  process.stderr.write("The document Q&A runner could not start.\n");
  process.exitCode = 1;
});
