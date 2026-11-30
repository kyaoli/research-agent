export class RunError extends Error {
  readonly code: string;

  constructor(code: string, message: string) {
    super(message);
    this.code = code;
  }
}

export const TIMED_OUT = new RunError("DEADLINE_EXCEEDED", "The run exceeded its deadline.");
export const CANCELLED = new RunError("CANCELLED", "The run was cancelled.");
