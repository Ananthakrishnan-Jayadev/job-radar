import { FileText } from "lucide-react";
import { useState } from "react";
import { api } from "../api";
import { useApp } from "../state";
import TaskStatus from "./TaskStatus";

/** Starts a resume and cover letter tailored to this job (Word + PDF, in data/applications),
 * then shows its progress and result. One runs at a time. */
export default function TailorButton({ jobId }: { jobId: number }) {
  const { task, runTask } = useApp();
  const [error, setError] = useState<string | null>(null);
  const busy = task?.running && task.name === "tailor";

  return (
    <>
      {!busy && (
        <button
          type="button"
          disabled={task?.running}
          title={task?.running ? "Another task is running; wait for it to finish." : undefined}
          onClick={() => runTask(() => api.tailorJob(jobId), setError)}
        >
          <FileText size={15} aria-hidden="true" />
          Generate resume and cover letter
        </button>
      )}
      {error && <p className="error" role="alert">{error}</p>}
      <TaskStatus name="tailor" />
    </>
  );
}
