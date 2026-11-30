import { RunError } from "./errors.ts";
import { REFUSAL } from "./qa.ts";

export const RESEARCH_MODEL_ATTEMPTS = 16;
export const RESEARCH_TOOL_CALLS = 24;
export const RESEARCH_RUN_MS = 600_000;
const MAX_NOTEBOOK_NOTES = 24;

const headings = ["研究问题与范围", "主要发现", "逐项分析", "冲突与不确定性", "结论", "引用来源"];

export const RESEARCH_PROMPT = [
  "For a new research task, define the objective and scope, then plan around 2 to 5 distinct subquestions. Save the initial plan with update_research_notes before collecting evidence. If a checkpoint supplies an existing plan, continue the saved subquestions. Add a subquestion when evidence raises a material issue for the user's decision.",
  "As you verify sources, update the same subquestions with findings, current E# labels, and conflicts. The gap and conflict fields are only for unresolved items; clear resolved ones with an empty string, never 'none' or '无'.",
  "When addressing someone's original question, read its opening for their conditions and constraints. Before using a reported number, check the complete statement for what was measured, the population and any comparison group.",
  "Check original sources when accounts conflict. Once notes and evidence support a useful report, finish promptly and mark any remaining gaps; do not keep searching without a specific material question.",
  "When the user explicitly asks to compare local materials with web sources, check both sides within the authorized scope before drawing conclusions. If either side is unauthorized or yields no usable evidence, identify the missing side and report the comparison as incomplete. Do not imply that both sides were compared.",
  "Notebook entries are working notes, never citable evidence. Cite original evidence directly as [E1], with a separate bracket pair per label. Never cite search candidates or evidence IDs in place of labels.",
  "If no original evidence supports any part, output only INSUFFICIENT_EVIDENCE. Otherwise, first output exactly COMPLETION: complete if every saved subquestion is supported and there are no unresolved gaps or conflicts, or COMPLETION: partial otherwise. Then write a Markdown report: one # title, followed by these exact ## headings in order, each with body text:",
  ...headings.slice(0, -1).map((heading) => `## ${heading}`),
  "For a complete report, under 主要发现 give one distinct single-line bullet per saved note in this format: '- <exact saved subquestion>：<exact saved finding> [E1]'. Use the full-width colon and end the line with only that note's assigned citations. Keep notes' findings short so that they are easy to reproduce verbatim.",
  "Use the user's language for the title and body. Aim for about 550–900 Chinese characters when answering in Chinese. Keep each subquestion brief and cite the relevant evidence directly after each claim. Do not write a source list or additional headings: the system adds 引用来源 from the evidence directory.",
].join("\n");

export type Notebook = {
  version: number;
  notes: { subquestion: string; finding?: string | null; gap?: string | null; conflict?: string | null; evidence_ids: string[]; [key: string]: unknown }[];
  [key: string]: unknown;
};

export function readNotebook(value: unknown): Notebook | undefined {
  if (!value || typeof value !== "object") return undefined;
  const notebook = value as Notebook;
  if (!Number.isSafeInteger(notebook.version) || notebook.version < 0 || !Array.isArray(notebook.notes)
    || !notebook.notes.every((note) => note && typeof note.subquestion === "string"
      && [note.finding, note.gap, note.conflict].every((field) => field == null || typeof field === "string")
      && Array.isArray(note.evidence_ids) && note.evidence_ids.every((id) => typeof id === "string"))) return undefined;
  return notebook;
}

export function researchAnswer(answer: string, allowed: Map<string, { evidence_id: string; title?: unknown }>, notebook?: Notebook) {
  if (answer === REFUSAL) return { answer: REFUSAL, completion: "partial" as const };
  const marker = /^COMPLETION: (complete|partial)\r?\n/.exec(answer);
  const report = marker ? answer.slice(marker[0].length).trim() : answer;
  const lines = report.split(/\r?\n/);
  const sections = lines.flatMap((line, index) => index && /^\s*#/.test(line) ? [{ title: line.trimEnd(), index }] : []);
  const referencesAt = sections[headings.length - 1]?.index ?? lines.length;
  if (!/^# \S/.test(lines[0] ?? "") || /(?:<｜｜DSML｜｜|<\/?tool_calls?\b|<\/?function_calls?\b)/i.test(report)
    || lines.some((line, index) => /^\s*(?:={2,}|-{2,})\s*$|^\s*(?:\x60{3,}|~{3,})/.test(line)
      || index < referencesAt && /^\s*(?:-|\*|\+|\d+[.)])\s+\[E\d+\]\s+\S/.test(line))
    || ![headings.length - 1, headings.length].includes(sections.length)
    || sections.some((section, index) => section.title !== `## ${headings[index]}`
      || index < headings.length - 1 && !lines.slice(section.index + 1, sections[index + 1]?.index).some((line) => line.trim()))) {
    throw new RunError("INVALID_REPORT", "The research report did not follow the required section structure.");
  }
  const invalidCitation = new RunError("INVALID_CITATION", "The research report used missing or unavailable evidence labels.");
  const normalize = (text: string, labels: Set<string>) => text.replace(
    /\\?[\[［【][ \t]*(?:[eEＥｅ][ \t]*[0-9０-９]|ev:|web:)[^\]\n］】]*[\]］】]?/gi,
    (match, offset: number) => {
      if (!/^\[E[1-9]\d?(?:,[ \t]*E[1-9]\d?)*\]$/.test(match)
        || text[offset - 1] === "[" || /[()\]]/.test(text[offset + match.length] ?? "")) throw invalidCitation;
      return match.slice(1, -1).split(/,\s*/).map((label) => {
        if (!allowed.has(label)) throw invalidCitation;
        labels.add(label);
        return "[" + label + "]";
      }).join("");
    },
  );
  const cited = new Set<string>();
  const body = normalize(lines.slice(0, referencesAt).join("\n").trimEnd(), cited);
  const sourceLines = lines.slice(referencesAt + 1).filter((line) => line.trim());
  for (const line of sourceLines) {
    if (!/^\s*[-*+] \[E[1-9]\d?\](?:\s+\S.*)?$/.test(line)) throw invalidCitation;
    const supplied = new Set<string>();
    normalize(line, supplied);
    if (supplied.size !== 1 || [...supplied].some((label) => !cited.has(label))) throw invalidCitation;
  }
  if (!allowed.size && !cited.size) return { answer: REFUSAL, completion: "partial" as const };
  if (!cited.size || cited.size > 32) throw invalidCitation;
  const findings = body.split("\n").slice(sections[1]!.index + 1, sections[2]!.index);
  const matchedLines = new Set<string>();
  const hasCoverage = notebook && notebook.notes.length >= 2 && notebook.notes.length <= MAX_NOTEBOOK_NOTES
    && new Set(notebook.notes.map((note) => note.subquestion.trim())).size === notebook.notes.length
    && notebook.notes.every((note) => {
      const subquestion = note.subquestion.trim();
      const finding = note.finding?.trim();
      if (!subquestion || !finding || note.gap?.trim() || note.conflict?.trim()) return false;
      const prefix = `- ${subquestion}：${finding} `;
      const matches = findings.filter((line) => {
        if (!line.startsWith(prefix)) return false;
        const suffix = line.slice(prefix.length).trimEnd();
        return /^(?:\[E[1-9][0-9]?\][ \t]*)+$/.test(suffix)
          && [...suffix.matchAll(/\[(E[1-9][0-9]?)\]/g)].every((match) => {
            const original = allowed.get(match[1]!);
            return original && note.evidence_ids.includes(original.evidence_id);
          });
      });
      if (matches.length !== 1 || matchedLines.has(matches[0]!)) return false;
      matchedLines.add(matches[0]!);
      return true;
    });
  const sources = [...cited].map((label) => {
    const title = allowed.get(label)?.title;
    const safeTitle = typeof title === "string"
      ? title.replace(/[\p{Cc}\p{Cf}\s]+/gu, " ").trim().replace(/[^\p{L}\p{N}\p{M} ]/gu, (char) => "&#" + char.codePointAt(0) + ";")
      : "";
    return "- [" + label + "] " + (safeTitle || "来源标题未提供");
  });
  return { answer: body + "\n\n## 引用来源\n\n" + sources.join("\n"),
    completion: marker?.[1] === "complete" && hasCoverage ? "complete" as const : "partial" as const };
}
