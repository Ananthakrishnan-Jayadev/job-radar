import { FileText } from "lucide-react";
import { useEffect, useState } from "react";
import { api } from "../api";
import type { TaskState } from "../types";

/** Starts a resume and cover letter tailored to this job (Word + PDF, in data/applications)
 * and follows its progress. Each job runs on its own, so several can run at once. */
export default function TailorButton({ jobId }: { jobId: number }) {
  const [state, setState] = useState<TaskState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [started, setStarted] = useState(0);

  // Read this job's run; while it runs, check again every 2 seconds.
  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const check = async () => {
      try {
        const s = await api.tailorState(jobId);
        if (stopped) return;
        setState(s);
        if (s.running) timer = setTimeout(check, 2000);
      } catch {
        if (!stopped) timer = setTimeout(check, 5000);
      }
    };
    check();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [jobId, started]);

  async function start() {
    setError(null);
    try {
      setState(await api.tailorJob(jobId));
      setStarted((n) => n + 1);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  const running = state?.running;
  return (
    <>
      {!running && (
        <button type="button" onClick={start}>
          <FileText size={15} aria-hidden="true" />
          {state?.finished_at ? "Generate again" : "Generate resume and cover letter"}
        </button>
      )}
      {running && (
        <p className="task-status" aria-live="polite">
          {state.done === 0 ? "Waiting for a free slot, or starting" : "Writing your resume and cover letter"}: step{" "}
          {state.done} of {state.total || "?"}
          <progress max={state.total || 1} value={state.done} />
        </p>
      )}
      {error && <p className="error" role="alert">{error}</p>}
      {!running && state?.error && <p className="error" role="alert">That stopped with an error: {state.error}</p>}
      {!running && state?.result && <p className="task-status done">{state.result}</p>}
    </>
  );
}
