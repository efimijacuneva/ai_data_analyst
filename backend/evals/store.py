"""The run directory of a paced real-model evaluation.

A run can stop at any point (the daily token budget, a rate limit, Ctrl+C); the same command
resumes it, because every finished case is on disk:

    eval-runs/                  (ignored by git and by the image build)
      usage.json                tokens per UTC day, shared by every run here (pacing.py)
      <run>/
        manifest.json           provider, model, prompt versions, case and data hashes, settings
        results.jsonl           one finished case per line: scores, calls, tokens, the summary,
                                the plan that ran, its SQL and why planning attempts failed

Only newline-terminated lines count: a line cut off by a crash is ignored, and its case runs
again. A run directory made with another model, other prompts, cases, data or settings is
refused rather than mixed. No prompt is stored; a record keeps the model's final summary and
the fragments the grounding check rejected, so real answers can be read afterwards. The SQL
is stored without its bound parameter values, and a rejected planning attempt only as field
paths and rule codes (diagnostics.py): never a message or any text of a rejected answer.
"""

import datetime as dt
import hashlib
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agents.prompts import (
    ML_PLANNER_PROMPT_VERSION,
    ML_REPORT_PROMPT_VERSION,
    PLANNER_PROMPT_VERSION,
    REPORT_PROMPT_VERSION,
    ROUTER_PROMPT_VERSION,
)
from app.agents.report import ReportNarrative
from app.core.config import Settings
from app.llm.base import LLMProvider
from app.llm.structured import LLMCallRecord

MANIFEST_FILE = "manifest.json"
RESULTS_FILE = "results.jsonl"
USAGE_FILE = "usage.json"  # in the parent directory: one quota, shared by the runs there

LayerStatus = Literal["pass", "fail", "n/a"]
SettingValue = str | int | float | bool | None


class RunStoreError(Exception):
    """The run directory cannot be used (another run's directory, or a damaged record)."""


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Manifest(BaseModel):
    """What a run's results depend on; a resumed run must match it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal[1] = 1
    provider: str
    model: str
    prompt_versions: dict[str, str]
    cases_sha256: str
    datasets_sha256: dict[str, str]  # file name -> hash
    settings: dict[str, SettingValue]  # the settings that change answers (never a secret)
    created_at: str

    def differences(self, other: "Manifest") -> list[str]:
        mine = self.model_dump(exclude={"created_at"})
        theirs = other.model_dump(exclude={"created_at"})
        return [
            f"{key}: the run has {mine[key]!r}, this command has {theirs[key]!r}"
            for key in mine
            if mine[key] != theirs[key]
        ]


def build_manifest(
    provider: LLMProvider, cases_path: Path, datasets: Iterable[Path], settings: Settings
) -> Manifest:
    return Manifest(
        provider=provider.name,
        model=provider.model,
        prompt_versions={
            "route": ROUTER_PROMPT_VERSION,
            "plan": PLANNER_PROMPT_VERSION,
            "ml_plan": ML_PLANNER_PROMPT_VERSION,
            "report": REPORT_PROMPT_VERSION,
            "ml_report": ML_REPORT_PROMPT_VERSION,
        },
        cases_sha256=sha256_file(cases_path),
        datasets_sha256={path.name: sha256_file(path) for path in sorted(set(datasets))},
        settings={
            "agent_planner": settings.agent_planner,
            "agent_max_planning_attempts": settings.agent_max_planning_attempts,
            "agent_report_narrative": settings.agent_report_narrative,
            "llm_max_output_tokens": settings.llm_max_output_tokens,
            "llm_temperature": settings.llm_temperature,
            "llm_effort": settings.llm_effort,
            "llm_openai_response_format": settings.llm_openai_response_format,
        },
        created_at=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
    )


class PlanIssue(BaseModel):
    """Why one planning attempt was rejected: its number, whether the model's answer had the
    wrong structure (``answer``) or a well-formed plan broke the dataset's rules
    (``validation``), the field path and the rule code."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attempt: int
    stage: Literal["answer", "validation"]
    path: str
    code: str


class CaseRecord(BaseModel):
    """One finished case: its scores and what the model did (never the prompts).

    ``outcome`` is ``too_large`` when the provider refused one of the case's requests as larger
    than it accepts (a limit of the provider's tier, not the model's answer): the case is
    finished, so a resumed run skips it, but it is not scored (no layers)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    category: str
    question: str
    outcome: Literal["scored", "too_large"] = "scored"  # absent in older records: scored
    passed: bool
    layers: dict[str, LayerStatus]
    reasons: list[str]
    status: str
    code: str | None
    intent: str | None
    planning_attempts: int
    narrative: ReportNarrative | None  # summary, points, caveats, source, rejected fragments
    calls: list[LLMCallRecord]  # task, attempt, status, error code, tokens, latency
    finished_at: str
    # Diagnostics (absent in older records). The plan that ran (after the answer rules), as
    # JSON; its filter values are the constants the model chose, not dataset rows.
    plan: dict[str, Any] | None = None
    ml_plan: dict[str, Any] | None = None
    sql: str | None = None  # the compiled query; values are bound parameters, not stored
    plan_issues: list[PlanIssue] = Field(default_factory=list)

    @property
    def tokens(self) -> int:
        return sum(call.usage.total or 0 for call in self.calls)


class RunStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.manifest_path = directory / MANIFEST_FILE
        self.results_path = directory / RESULTS_FILE

    @property
    def usage_path(self) -> Path:
        return self.directory.parent / USAGE_FILE

    def read_manifest(self) -> Manifest | None:
        if not self.manifest_path.exists():
            return None
        return Manifest.model_validate_json(self.manifest_path.read_text(encoding="utf-8"))

    def open(self, manifest: Manifest) -> None:
        """Start the run, or check that the existing one was made the same way."""
        existing = self.read_manifest()
        if existing is not None:
            differences = existing.differences(manifest)
            if differences:
                raise RunStoreError(
                    "this run directory belongs to a different run: " + "; ".join(differences)
                )
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        partial = self.manifest_path.with_name(MANIFEST_FILE + ".tmp")
        partial.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
        partial.replace(self.manifest_path)

    def completed(self) -> dict[str, CaseRecord]:
        """Finished cases by id (read only: a cut-off last line is ignored, not removed)."""
        if not self.results_path.exists():
            return {}
        text = self.results_path.read_text(encoding="utf-8")
        records: dict[str, CaseRecord] = {}
        for number, line in enumerate(text[: text.rfind("\n") + 1].splitlines(), start=1):
            if not line.strip():
                continue
            try:
                record = CaseRecord.model_validate_json(line)
            except ValidationError:
                raise RunStoreError(
                    f"{self.results_path} line {number} is not a valid case record"
                ) from None
            records[record.id] = record
        return records

    def append(self, record: CaseRecord) -> None:
        """Add a finished case, durably (flushed to disk before the next case starts)."""
        self.directory.mkdir(parents=True, exist_ok=True)
        self._drop_cut_off_line()
        with self.results_path.open("a", encoding="utf-8") as stream:
            stream.write(record.model_dump_json() + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def _drop_cut_off_line(self) -> None:
        if not self.results_path.exists():
            return
        data = self.results_path.read_bytes()
        if not data or data.endswith(b"\n"):
            return
        partial = self.results_path.with_name(RESULTS_FILE + ".tmp")
        partial.write_bytes(data[: data.rfind(b"\n") + 1])
        partial.replace(self.results_path)
