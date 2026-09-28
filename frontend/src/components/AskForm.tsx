import { useRef, useState } from "react";
import type { FormEvent } from "react";
import { useNavigate } from "react-router";

import { submitJob } from "../api/endpoints";
import type { JobType } from "../api/types";
import { ErrorMessage } from "./feedback";

const MAX_QUESTION = 2000;

const EXAMPLES: Record<JobType, string[]> = {
  analysis: ["total revenue by category", "monthly revenue trend", "customers by region"],
  ml: ["predict churn"],
};

interface Props {
  datasetId: string;
  versionId?: string;
}

/** Question → job. Submitting creates exactly one job, then opens its page. */
export function AskForm({ datasetId, versionId }: Props) {
  const navigate = useNavigate();
  const [jobType, setJobType] = useState<JobType>("analysis");
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const submitting = useRef(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const text = question.trim();
    if (!text || submitting.current) return;
    submitting.current = true; // guards double clicks before the re-render disables the button
    setBusy(true);
    setError(null);
    try {
      const job = await submitJob(datasetId, jobType, text, versionId);
      navigate(`/jobs/${job.id}`);
    } catch (reason) {
      setError(reason);
      submitting.current = false;
      setBusy(false);
    }
  };

  return (
    <form className="card form" onSubmit={submit} aria-label="Ask a question">
      <h2>Ask a question</h2>
      <fieldset className="choice">
        <legend>What should the platform do?</legend>
        <label>
          <input
            type="radio"
            name="job_type"
            value="analysis"
            checked={jobType === "analysis"}
            onChange={() => setJobType("analysis")}
          />
          <span>
            <strong>Analyse</strong>
            <span className="muted small">
              {" "}
              · totals, trends, comparisons computed from the data
            </span>
          </span>
        </label>
        <label>
          <input
            type="radio"
            name="job_type"
            value="ml"
            checked={jobType === "ml"}
            onChange={() => setJobType("ml")}
          />
          <span>
            <strong>Predict</strong>
            <span className="muted small">
              {" "}
              · train and evaluate a model (classification or regression)
            </span>
          </span>
        </label>
      </fieldset>
      <label>
        Question
        <textarea
          rows={3}
          maxLength={MAX_QUESTION}
          required
          value={question}
          placeholder={jobType === "ml" ? "e.g. predict churn" : "e.g. total revenue by category"}
          onChange={(event) => setQuestion(event.target.value)}
        />
      </label>
      <p className="muted small">
        Examples:{" "}
        {EXAMPLES[jobType].map((example, index) => (
          <span key={example}>
            {index > 0 && ", "}
            <button type="button" className="button link" onClick={() => setQuestion(example)}>
              {example}
            </button>
          </span>
        ))}
      </p>
      {error !== null && <ErrorMessage error={error} />}
      <button type="submit" className="button primary" disabled={busy || !question.trim()}>
        {busy ? "Submitting…" : "Run"}
      </button>
    </form>
  );
}
