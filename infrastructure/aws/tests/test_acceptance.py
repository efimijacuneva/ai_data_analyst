"""The A0-A9 evaluation (scripts/acceptance.py): a genuinely complete run passes; every threshold
holds at its fixed value; and every piece of evidence that is omitted, corrupted, or belongs to
another run or release fails the criterion it supports, for the stated reason (no false PASS).
The review's counterexamples are reproduced one by one (CODEX_COUNTEREXAMPLES)."""

import argparse
import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
import acceptance  # noqa: E402
import memory_benchmark as mb  # noqa: E402

MIB = 1024 * 1024
TAG = "sha-" + "2" * 40
D = "sha256:" + "a" * 64
HOST_DIGEST = "sha256:" + "b" * 64
IMAGES = {"ADA_BACKEND_IMAGE": f"reg.example/ai-data-analyst-backend:{TAG}@{D}",
          "ADA_FRONTEND_IMAGE": f"reg.example/ai-data-analyst-frontend:{TAG}@{D}",
          "ADA_MLFLOW_IMAGE": f"reg.example/ai-data-analyst-mlflow:{TAG}@{D}"}  # fmt: skip
RUNNING = {"api": IMAGES["ADA_BACKEND_IMAGE"], "worker": IMAGES["ADA_BACKEND_IMAGE"],
           "frontend": IMAGES["ADA_FRONTEND_IMAGE"], "mlflow": IMAGES["ADA_MLFLOW_IMAGE"]}  # fmt: skip
RELEASE = {"tag": TAG, "images": IMAGES, "host_digest": HOST_DIGEST, "running": RUNNING}
RUN_ID = "c" * 32
FILES = {"report.json": "1" * 64, "samples.jsonl": "2" * 64}
SINCE, UNTIL = 1000.0, 1100.0
LEASE = 30
CAPACITY = {"ADMISSION_UPLOAD_SLOTS": 1, "ADMISSION_QUERY_SLOTS": 2, "ADMISSION_TRAINING_SLOTS": 1,
            "ML_MAX_MODEL_LOADS": 2, "ADMISSION_LEASE_SECONDS": LEASE}  # fmt: skip
IMAGE_ID = "sha256:" + "e" * 64


def _runtime(container: str, **settings: int) -> dict[str, Any]:
    return {"container": container, "image": IMAGES["ADA_BACKEND_IMAGE"], "image_id": IMAGE_ID,
            "repo_digests": [f"reg.example/ai-data-analyst-backend@{D}"], "source": acceptance.RUNTIME_SOURCE,
            "settings": {**CAPACITY, **settings}}  # fmt: skip


def _configuration(**settings: int) -> dict[str, Any]:
    """The capacity settings as the release's file sets them and as the api and worker run them."""
    return {"settings_file": {"path": f"/opt/ada/releases/{TAG}/env/acceptance.env", "values": {**CAPACITY, **settings}},
            "runtime": {"api": _runtime("1" * 64, **settings), "worker": _runtime("2" * 64, **settings)}}  # fmt: skip


def _hosts(available_mib: float = 900, swap_mib: float = 100, swap_in_pages_per_second: float = 0) -> list[dict[str, Any]]:
    return [{"t": SINCE + i, "kind": "host", "total": 4 * 1024 * MIB, "available": int(available_mib * MIB),
             "swap_total": 1024 * MIB, "swap_free": int((1024 - swap_mib) * MIB),
             "swap_in_pages": int(i * swap_in_pages_per_second), "swap_out_pages": 0}
            for i in range(int(UNTIL - SINCE) + 1)]  # fmt: skip


WINDOW = [1048.0, 1075.5]  # the combined maximum's every-slot window, inside its phase (1046-1080)


def _phases() -> list[dict[str, Any]]:
    """Every required phase, in order, one after another, each timed within the run: the combined
    maximum from 1046 to 1080, the MLflow check after it."""
    phases = []
    for i, (name, group) in enumerate(acceptance.REQUIRED_PHASES[:15]):
        phases.append({"name": name, "group": group, "ok": True, "start": SINCE + 1 + i * 3, "end": SINCE + 3 + i * 3})
    phases.append({"name": "heavy: combined maximum", "group": "heavy", "ok": True, "start": 1046.0, "end": 1080.0})
    phases.append({"name": "check: MLflow tracking", "group": "check", "ok": True, "start": 1081.0, "end": 1085.0})
    by_name = {p["name"]: p for p in phases}
    by_name["heavy: concurrency"]["active_ratios"] = {"ml job": 1.4, "analysis job": 1.1, "training": 1.9, "upload": 1.2}
    by_name["heavy: combined maximum"]["overlap"] = {
        "expected": {"upload": 1, "query": 2, "training": 1}, "peaks": {"upload": 1, "query": 2, "training": 1},
        "window": list(WINDOW), "core_seconds": 27.5, "full_seconds": 21.0,
        "model_loads_peak_in_window": 2, "model_loads_wanted": 2}  # fmt: skip
    return phases


def _evidence() -> dict[str, Any]:
    """A genuinely complete, consistent run of one release: passes every criterion."""
    bound = {"run_id": RUN_ID, "release": copy.deepcopy(RELEASE)}
    return {
        "report": {"telemetry": {"complete": True, "problems": []}, "phases": _phases(),
                   "oom_events": dict.fromkeys(acceptance.MEASURED_SERVICES, 0),
                   "restarts": dict.fromkeys(acceptance.MEASURED_SERVICES, 0),
                   "oom_killed": dict.fromkeys(acceptance.MEASURED_SERVICES, False),
                   "health": {"p95_ms": 120.0, "failed": 0, "probes": 98},
                   "postgres_connections": {"peak_total": 14, "polls": 20, "answered": 20},
                   "criteria": {"P7 MLflow keeps this run's tracking": True}},
        "hosts": _hosts(),
        "run": {"run_id": RUN_ID, "since": SINCE, "until": UNTIL, "kernel_readable": True,
                "host_events_readable": True, "kernel_oom": [], "docker_events": [],
                "release": copy.deepcopy(RELEASE), "release_at_end": copy.deepcopy(RELEASE),
                "configuration": _configuration(), "configuration_at_end": _configuration(),
                "files": dict(FILES), "logs": {"ok": True, "records": 5400, "malformed": 0, "other_lines": 3},
                "http_5xx": [], "provoked_busy": {}, "admission_events": {n: 0 for n in acceptance.A8_FORBIDDEN},
                "admissions_granted": 180, "answer_bytes": [3000, 22777]},
        "browser": {**copy.deepcopy(bound), "exit": 0, "result_line": "RESULT: ALL CHECKS PASSED"},
        "drills": {
            **copy.deepcopy(bound), "lease_seconds": LEASE, "configuration": _configuration(),
            "redis_cut_off": {"status": 503, "granted": 10.0, "redis_stopped": 13.0, "revoked": [33.0],
                              "step_stopped": [34.0], "seconds_to_spare": [6.1], "logs_complete": True,
                              "healthy_again": True},
            "redis_restart": {"training_status": 201, "granted": 50.0, "redis_restarted": 53.0,
                              "training_released": 80.0, "training_revoked": [], "job_status": "succeeded",
                              "job_granted": 85.0, "reopens_at": 83.5, "lease_state_read": True, "logs_complete": True},
            "state_lost": {"training_status": 503, "granted": 100.0, "state_deleted": 103.0, "revoked_lost": [110.0],
                           "step_stopped": [111.0], "job_status": "succeeded", "job_granted": 134.0,
                           "reopens_at": 133.5, "lease_state_read": True, "logs_complete": True},
            "api_killed": {"granted": 200.0, "api_killed": 203.0, "api_exited_after_s": 0.5, "training_status": -1,
                           "lease_state_read": True, "lease_holders_after_kill": [229.0],
                           "api_healthy_again": True, "job_status": "succeeded", "job_granted": 229.8,
                           "logs_complete": True},
            "backup_off_server": {"exit": 0}, "restore_on_server": {"restored": True},
        },
        "manual": {item: {**copy.deepcopy(bound), "passed": True, "detail": f"{item}: done, as the runbook says"}
                   for item in acceptance.MANUAL_ITEMS},
        "files": dict(FILES),
    }  # fmt: skip


def _evaluate(e: dict[str, Any]) -> dict[str, Any]:
    return acceptance.evaluate(e["report"], e["hosts"], e["run"], e["browser"], e["drills"], e["manual"], e["files"])


def _failed(result: dict[str, Any]) -> list[str]:
    return [name.split(" ", 1)[0] for name, ok in result["criteria"].items() if not ok]


def _phase(e: dict[str, Any], name: str) -> dict[str, Any]:
    return next(p for p in e["report"]["phases"] if p["name"] == name)


def test_a_complete_run_within_every_threshold_passes() -> None:
    result = _evaluate(_evidence())

    assert result["passed"], result["why"]
    assert result["why"] == {}


def test_the_required_phases_are_the_ones_the_benchmark_runs() -> None:
    import inspect

    source = inspect.getsource(mb.cmd_run)
    for name, group in acceptance.REQUIRED_PHASES:
        assert f'"{name}", "{group}"' in source, name


# --- the thresholds, at their fixed values ---------------------------------------------------------


@pytest.mark.parametrize(("available", "passes"), [(400, True), (399, False)])
def test_a3_host_memory_at_its_threshold(available: float, passes: bool) -> None:
    e = _evidence()
    e["hosts"] = _hosts(available_mib=available)
    assert ("A3" not in _failed(_evaluate(e))) is passes


@pytest.mark.parametrize(("swap", "pages", "passes"), [(512, 0, True), (513, 0, False), (100, 1024, True),
                                                      (100, 1100, False)])  # fmt: skip
def test_a4_swap_in_use_and_swap_in_rate(swap: float, pages: float, passes: bool) -> None:
    e = _evidence()
    e["hosts"] = _hosts(swap_mib=swap, swap_in_pages_per_second=pages)
    assert ("A4" not in _failed(_evaluate(e))) is passes


@pytest.mark.parametrize(("peak", "passes"), [(22, True), (23, False)])
def test_a6_connections_with_the_probe(peak: int, passes: bool) -> None:
    e = _evidence()
    e["report"]["postgres_connections"]["peak_total"] = peak
    assert ("A6" not in _failed(_evaluate(e))) is passes


def test_a5_health_latency_and_the_active_ratio_threshold() -> None:
    slow, ratio = _evidence(), _evidence()
    slow["report"]["health"]["p95_ms"] = 500.0
    _phase(ratio, "heavy: concurrency")["active_ratios"]["training"] = 2.01

    assert "A5" in _failed(_evaluate(slow)) and "A5" in _failed(_evaluate(ratio))


def test_the_thresholds_are_the_ones_fixed_before_any_run() -> None:
    assert (acceptance.A3_MIN_AVAILABLE_MIB, acceptance.A4_MAX_SWAP_MIB, acceptance.A4_MAX_SWAP_IN_MIB_PER_SECOND,
            acceptance.A4_WINDOW_SECONDS, acceptance.A5_HEALTH_P95_MS, acceptance.A5_MAX_ACTIVE_RATIO,
            acceptance.A6_MAX_CONNECTIONS) == (400, 512, 4.0, 10, 500, 2.0, 22)  # fmt: skip


# --- evidence omitted, corrupted, or of another run: each fails, for its reason -------------------


def _resolve(e: dict[str, Any], path: str) -> tuple[Any, str]:
    """The container of a dotted path ("drills.api_killed.job_granted") and its last key."""
    *parents, last = path.split(".")
    node: Any = e
    for key in parents:
        node = node[int(key)] if key.isdigit() else node[key]
    return node, last


def _drop(path: str) -> Any:
    def apply(e: dict[str, Any]) -> None:
        node, last = _resolve(e, path)
        node.pop(int(last)) if isinstance(node, list) else node.pop(last)
    return apply


def _set(path: str, value: Any) -> Any:
    def apply(e: dict[str, Any]) -> None:
        node, last = _resolve(e, path)
        node[int(last) if last.isdigit() else last] = value
    return apply


def _in_phase(name: str, key: str, value: Any = None, drop: bool = False) -> Any:
    def apply(e: dict[str, Any]) -> None:
        phase = _phase(e, name)
        if drop:
            phase.pop(key)
        else:
            phase[key] = value
    return apply


def _without_phase(name: str) -> Any:
    return lambda e: e["report"].__setitem__("phases", [p for p in e["report"]["phases"] if p["name"] != name])


COMBINED = "heavy: combined maximum"


def _overlap(key: str, value: Any) -> Any:
    return lambda e: _phase(e, COMBINED)["overlap"].__setitem__(key, value)


# The review's counterexamples: each passed the evaluation before, and must fail now.
CODEX_COUNTEREXAMPLES = [
    ("only the timed and combined phases recorded (no light smokes, no largest inputs)",
     lambda e: e["report"].__setitem__("phases", [p for p in e["report"]["phases"]
                                                   if p["name"] in ("heavy: concurrency", COMBINED, "check: MLflow tracking")]),
     "A1", "workload manifest"),
    ("an empty workload list", _set("report.phases", []), "A1", "workload manifest"),
    ("unreadable /proc/vmstat: the swap-in counters null", lambda e: [h.update(swap_in_pages=None, swap_out_pages=None)
                                                                     for h in e["hosts"]], "A0", "swap counters"),
    ("unreadable /proc/vmstat in one sample only", lambda e: e["hosts"][40].update(swap_in_pages=None), "A0", "swap counters"),
    ("unreadable /proc/meminfo: available memory null", lambda e: e["hosts"][10].update(available=None), "A0", "counters"),
    ("the job granted inside the old window, before the dead holder's lease ran out",
     _set("drills.api_killed.job_granted", 225.0), "A9", "before the dead holder's lease ran out"),
    ("the dead holder's lease not recorded", _drop("drills.api_killed.lease_holders_after_kill"), "A9", "lease was not recorded"),
    ("two holders after the kill (the evidence is not the dead holder's alone)",
     _set("drills.api_killed.lease_holders_after_kill", [229.0, 240.0]), "A9", "lease was not recorded"),
    ("the job granted long after the lease ran out", _set("drills.api_killed.job_granted", 240.0), "A9", "after the lease ran out"),
    ("the job granted before the lost state's pause ended", _set("drills.state_lost.job_granted", 120.0), "A9", "before the pause"),
    ("no record of the pause after the restart", _drop("drills.redis_restart.reopens_at"), "A9", "reopened after the restart"),
    ("no host-bundle digest", lambda e: [r.pop("host_digest") for r in (e["run"]["release"], e["run"]["release_at_end"])],
     "A0", "host bundle's digest"),
    ("a malformed host-bundle digest", lambda e: [r.update(host_digest="sha256:short") for r in
                                                  (e["run"]["release"], e["run"]["release_at_end"])], "A0", "host bundle's digest"),
    ("another host bundle at the end of the run", _set("run.release_at_end.host_digest", "sha256:" + "c" * 64),
     "A0", "release at the end"),
    ("drills of another host bundle", _set("drills.release.host_digest", "sha256:" + "c" * 64), "A9", "no drills of this run"),
    ("a browser smoke of other images", _set("browser.release.images.ADA_FRONTEND_IMAGE",
                                             f"reg.example/ai-data-analyst-frontend:{TAG}@sha256:" + "d" * 64), "A1", "browser smoke"),
    ("no runtime identity recorded", _drop("run.release.running"), "A0", "running images"),
    ("one service's runtime image missing", _drop("run.release.running.worker"), "A0", "worker ran None"),
    ("an image of another repository under the key", _set("run.release.images.ADA_MLFLOW_IMAGE",
                                                            f"reg.example/ai-data-analyst-backend:{TAG}@{D}"), "A0", "ADA_MLFLOW_IMAGE"),
    ("an image under another tag", _set("run.release.images.ADA_BACKEND_IMAGE",
                                        f"reg.example/ai-data-analyst-backend:sha-{'9' * 40}@{D}"), "A0", "ADA_BACKEND_IMAGE"),
    ("a run id that is not one", _set("run.run_id", "x"), "A0", "run id"),
]  # fmt: skip

def _hosts_at(times: list[float]) -> list[dict[str, Any]]:
    base = _hosts()[0]
    return [{**base, "t": t} for t in times]


def _in_runtime(path: str, value: Any) -> Any:
    """Set one field in the run's runtime configuration at both ends (and in the drills' copy)."""
    def apply(e: dict[str, Any]) -> None:
        for configuration in (e["run"]["configuration"], e["run"]["configuration_at_end"], e["drills"]["configuration"]):
            node, last = _resolve(configuration, path)
            node[last] = value
    return apply


def _everywhere(**settings: int) -> Any:
    """Another capacity everywhere: the settings file, the api, the worker, both ends, the drills."""
    def apply(e: dict[str, Any]) -> None:
        e["run"]["configuration"], e["run"]["configuration_at_end"] = _configuration(**settings), _configuration(**settings)
        e["drills"]["configuration"] = _configuration(**settings)
    return apply


def _phase_at(name: str, other: str) -> Any:
    return lambda e: _phase(e, name).update(start=_phase(e, other)["start"], end=_phase(e, other)["end"])


# The third review's counterexamples: each must fail, on its criterion, for its reason (16 of them
# were reproduced first as false passes of the evaluator as it was before).
THIRD_REVIEW_COUNTEREXAMPLES = [
    # A: timestamps and coverage
    ("90 identical samples at t=1015 in a 100 s run", lambda e: e.update(hosts=_hosts_at([1015.0] * 90)),
     "A0", "repeat or go back in time"),
    ("the first half of the run only, every sample twice",
     lambda e: e.update(hosts=_hosts_at(sorted([SINCE + i for i in range(46)] * 2))), "A0", "repeat or go back in time"),
    ("samples out of order", lambda e: e.update(hosts=list(reversed(e["hosts"]))), "A0", "repeat or go back in time"),
    ("a NaN timestamp", lambda e: e["hosts"][50].update(t=float("nan")), "A0", "without a valid timestamp"),
    ("an infinite timestamp", lambda e: e["hosts"][50].update(t=float("inf")), "A0", "without a valid timestamp"),
    ("a text timestamp", lambda e: e["hosts"][50].update(t="1050"), "A0", "without a valid timestamp"),
    ("a boolean timestamp", lambda e: e["hosts"][50].update(t=True), "A0", "without a valid timestamp"),
    ("a sample that is not an object", lambda e: e["hosts"].insert(50, None), "A0", "without a valid timestamp"),
    ("no sample in the first 9 s of the measured run", lambda e: e.update(hosts=[h for h in e["hosts"] if h["t"] >= 1010]),
     "A0", "do not cover the measured run"),
    ("no sample in the last 8 s of the measured run", lambda e: e.update(hosts=[h for h in e["hosts"] if h["t"] <= 1077]),
     "A0", "do not cover the measured run"),
    ("a sample outside the run", lambda e: e["hosts"].append({**_hosts()[0], "t": UNTIL + 50}), "A0", "outside the run"),
    ("a 15 s hole in the every-slot window, hidden by duplicates", lambda e: e.update(hosts=sorted(
        [h for h in e["hosts"] if not 1053 < h["t"] < 1069] + [h for h in e["hosts"] if 1048 <= h["t"] <= 1053] * 3,
        key=lambda h: h["t"])), "A1", "no host telemetry while every slot was held"),
    ("the every-slot window sampled every other second only", lambda e: e.update(hosts=[
        h for h in e["hosts"] if not (1048 <= h["t"] <= 1076 and int(h["t"]) % 2)]), "A1", "no host telemetry while"),
    ("the swap-in counter going backwards", lambda e: [h.update(swap_in_pages=10_000_000 - 50_000 * i)
                                                        for i, h in enumerate(e["hosts"])], "A0", "went backwards"),
    ("too few samples for a swap-in rate", lambda e: e.update(hosts=e["hosts"][1:5]), "A4", "swap-in not measured"),
    ("more available memory than there is", lambda e: e["hosts"][20].update(available=8 * 1024 * MIB), "A0", "contradict"),
    ("a counter as text", lambda e: e["hosts"][20].update(available="900"), "A0", "swap counters as non-negative"),
    ("a negative counter", lambda e: e["hosts"][20].update(swap_free=-1), "A0", "swap counters as non-negative"),
    # B: the out-of-memory and restart counters
    *[(f"{key} null", _set(f"report.{key}", None), "A2", f"{key} not recorded")
      for key in ("oom_events", "restarts", "oom_killed")],
    ("oom_events 0 (a number, not one count per service)", _set("report.oom_events", 0), "A2", "oom_events not recorded"),
    ("restarts false", _set("report.restarts", False), "A2", "restarts not recorded"),
    ("oom_killed an empty list", _set("report.oom_killed", []), "A2", "oom_killed not recorded"),
    ("oom_killed {} (no service)", _set("report.oom_killed", {}), "A2", "oom_killed not recorded"),
    ("a service missing from the counters", _drop("report.oom_events.worker"), "A2", "oom_events not recorded"),
    ("an unknown service in the counters", _set("report.restarts.intruder", 0), "A2", "restarts not recorded"),
    ("an unread counter (null for one service)", _set("report.oom_events.api", None), "A2", "oom_events not recorded"),
    ("a count as text", _set("report.restarts.api", "0"), "A2", "restarts not recorded"),
    ("a count as false", _set("report.restarts.api", False), "A2", "restarts not recorded"),
    ("a negative count", _set("report.oom_events.postgres", -1), "A2", "oom_events not recorded"),
    ("OOMKilled as text", _set("report.oom_killed.api", "false"), "A2", "oom_killed not recorded"),
    ("OOMKilled unknown", _set("report.oom_killed.redis", None), "A2", "oom_killed not recorded"),
    # C: the phase entries
    ("a null entry alongside all 17 phases", lambda e: e["report"]["phases"].append(None), "A1", "is null, not a phase"),
    ("a string entry alongside all 17 phases", lambda e: e["report"]["phases"].append("heavy: concurrency"),
     "A1", 'is "heavy: concurrency", not a phase'),
    ("a number among the phases", lambda e: e["report"]["phases"].insert(3, 7), "A1", "is 7, not a phase"),
    ("an empty object among the phases", lambda e: e["report"]["phases"].insert(3, {}), "A1", "unexpected phase null"),
    ("a phase named by a list", lambda e: e["report"]["phases"].insert(3, {"name": ["idle"]}), "A1", 'unexpected phase ["idle"]'),
    ("two workloads at the same moment", _phase_at("light: ML smoke", "light: analysis smoke"), "A1", "starts before"),
    ("a NaN start", _in_phase("idle", "start", float("nan")), "A1", "not timed within the run"),
    ("an end before the start", _in_phase("idle", "end", SINCE), "A1", "not timed within the run"),
    ("a result as text", _in_phase("idle", "ok", "true"), "A1", "its result is"),
    ("phases not a list", _set("report.phases", {"idle": {}}), "A1", "not a list of phases"),
    ("phases null", _set("report.phases", None), "A1", "not a list of phases"),
    # 2: the runtime configuration
    ("a release permitting 4 model loads tested with 2", _everywhere(ML_MAX_MODEL_LOADS=4),
     "A1", "asked for 2 model loads at once; the release allows 4"),
    ("more model loads at once than the release allows", _overlap("model_loads_peak_in_window", 3), "A1", "more than the release's 2"),
    ("the worker running other training slots", _in_runtime("runtime.worker.settings.ADMISSION_TRAINING_SLOTS", 2),
     "A0", "worker runs ADMISSION_TRAINING_SLOTS=2, the release's settings file sets 1"),
    ("the api and worker both overridden (config.env)", lambda e: [
        _in_runtime(f"runtime.{s}.settings.ADMISSION_QUERY_SLOTS", 3)(e) for s in ("api", "worker")],
     "A0", "api runs ADMISSION_QUERY_SLOTS=3"),
    ("a setting missing from the settings file", _everywhere(ADMISSION_LEASE_SECONDS=None),  # type: ignore[arg-type]
     "A0", "ADMISSION_LEASE_SECONDS is None"),
    ("a setting outside the application's bounds", _everywhere(ML_MAX_MODEL_LOADS=17), "A0", "not a whole number from 1 to 16"),
    ("a setting as text", _in_runtime("settings_file.values.ADMISSION_UPLOAD_SLOTS", "1"), "A0", "ADMISSION_UPLOAD_SLOTS is '1'"),
    ("the api's settings not read", _in_runtime("runtime.api.settings", {}), "A0", "api: its running settings were not read"),
    ("the api running another image", _in_runtime("runtime.api.image", f"reg.example/ai-data-analyst-backend:{TAG}@sha256:{'9' * 64}"),
     "A0", "not the release's backend image"),
    ("the image not the release's by its digest", _in_runtime("runtime.worker.repo_digests", [f"reg.example/x@sha256:{'9' * 64}"]),
     "A0", "registry digest"),
    ("no container found", _in_runtime("runtime.api.container", ""), "A0", "no running container"),
    ("the worker not recorded", lambda e: [c["runtime"].pop("worker") for c in (e["run"]["configuration"],
                                                                                e["run"]["configuration_at_end"])],
     "A0", "recorded for"),
    ("api and worker on different images", _in_runtime("runtime.worker.image_id", "sha256:" + "f" * 64), "A0", "different images"),
    ("the configuration changed during the run", _set("run.configuration_at_end.runtime.worker.container", "3" * 64),
     "A0", "runtime configuration at the end"),
    ("the drills timed against another lease", _set("drills.lease_seconds", 60), "A9", "timed against a lease of 60 s"),
    ("the drills on another runtime configuration", _set("drills.configuration.runtime.api.settings.ADMISSION_QUERY_SLOTS", 3),
     "A9", "another runtime configuration"),
    ("the drills without their runtime configuration", _drop("drills.configuration"), "A9", "another runtime configuration"),
]  # fmt: skip

CORRUPTIONS = [
    # A1: the workload manifest
    *[(f"phase missing: {name}", _without_phase(name), "A1", "workload manifest") for name, _ in acceptance.REQUIRED_PHASES],
    ("a phase repeated", lambda e: e["report"]["phases"].insert(3, copy.deepcopy(e["report"]["phases"][2])), "A1", "repeated"),
    ("a phase the criteria do not know", lambda e: e["report"]["phases"].insert(4, {**e["report"]["phases"][4], "name": "light: extra"}),
     "A1", "unexpected"),
    ("phases out of order", lambda e: e["report"]["phases"].reverse(), "A1", "workload manifest"),
    ("a workload that failed", _in_phase("heavy: largest CSV upload", "ok", False), "A1", "workload failed: heavy: largest CSV upload"),
    ("a workload in the wrong group", _in_phase("light: ML smoke", "group", "heavy"), "A1", "not in the light group"),
    ("a workload timed outside the run", _in_phase("light: analysis smoke", "start", 900.0), "A1", "not timed within the run"),
    ("a workload without its times", _in_phase("idle", "end", drop=True), "A1", "not timed within the run"),
    # A1: a 5xx is accepted only as a verified, provoked SERVER_BUSY
    ("an unprovoked 503", _set("run.http_5xx", [{"status": 503, "path": "/x", "request_id": "r1"}]), "A1", "did not provoke"),
    ("a provoked 503 with another code", lambda e: (e["run"]["http_5xx"].append({"status": 503, "path": "/x", "request_id": "r1"}),
                                                    e["run"]["provoked_busy"].update(r1="INTERNAL_ERROR")), "A1", "did not provoke"),
    ("a 503 without a request id", _set("run.http_5xx", [{"status": 503, "path": "/x"}]), "A1", "did not provoke"),
    ("a 500", _set("run.http_5xx", [{"status": 500, "path": "/x", "request_id": "r2"}]), "A1", "did not provoke"),
    ("the 5xx answers not recorded", _drop("run.http_5xx"), "A1", "not recorded"),
    ("the provoked list not recorded", _drop("run.provoked_busy"), "A1", "not recorded"),
    # A1: the combined maximum must show its overlap, against the release's own slots
    ("the combined maximum without its overlap", _in_phase(COMBINED, "overlap", drop=True), "A1", "combined maximum"),
    ("every slot held for 2 s only", _overlap("full_seconds", 2.0), "A1", "combined maximum"),
    ("the upload and the training together for 3 s only", _overlap("core_seconds", 3.0), "A1", "combined maximum"),
    ("one model load at a time", _overlap("model_loads_peak_in_window", 1), "A1", "combined maximum"),
    ("one query slot of two used", _overlap("peaks", {"upload": 1, "query": 1, "training": 1}), "A1", "combined maximum"),
    ("the slots it filled are not the release's", lambda e: (_overlap("expected", {"upload": 1, "query": 1, "training": 1})(e),
                                                             _overlap("peaks", {"upload": 1, "query": 1, "training": 1})(e)),
     "A1", "combined maximum"),
    ("the runtime configuration not recorded", _drop("run.configuration"), "A0", "runtime configuration: not recorded"),
    ("a slot count of zero in the settings file", _set("run.configuration.settings_file.values.ADMISSION_QUERY_SLOTS", 0),
     "A0", "ADMISSION_QUERY_SLOTS is 0"),
    ("fewer loads wanted than the release allows", _overlap("model_loads_wanted", 1), "A1", "combined maximum"),
    ("the model-load limit not in the settings file", _drop("run.configuration.settings_file.values.ML_MAX_MODEL_LOADS"),
     "A0", "capacity settings were not recorded"),
    ("no host samples while every slot was held", _overlap("window", [2000.0, 2027.5]), "A1", "no host telemetry while"),
    ("a gap in the samples during the overlap", lambda e: e.update(hosts=[h for h in e["hosts"] if not 1050 <= h["t"] <= 1073]),
     "A1", "no host telemetry while"),
    ("a browser smoke of another run", _set("browser.run_id", "d" * 32), "A1", "browser smoke"),
    ("a browser smoke that failed", _set("browser.exit", 1), "A1", "browser smoke"),
    ("no browser smoke", lambda e: e.update(browser=None), "A1", "browser smoke"),
    # A9: mandatory drills, from their own times
    *[(f"drill {name} omitted", _drop(f"drills.{name}"), "A9", f"drill {name} missing") for name in acceptance.REQUIRED_DRILLS],
    ("the API's child not shown gone", _set("drills.api_killed.api_exited_after_s", None), "A9", "not shown gone"),
    ("the API killed before its training held the slot", _set("drills.api_killed.granted", 205.0), "A9", "holding its slot"),
    ("the dead holder's lease unreadable", _set("drills.api_killed.lease_state_read", False), "A9", "lease was not recorded"),
    ("a lease that ran out before the kill", _set("drills.api_killed.lease_holders_after_kill", [202.0]), "A9", "lease was not recorded"),
    ("the revocation before the deletion", _set("drills.state_lost.revoked_lost", [102.0]), "A9", "in that order"),
    ("the lost state's pause not recorded", _set("drills.state_lost.lease_state_read", False), "A9", "after the state was lost"),
    ("the job granted before the restart's pause ended", _set("drills.redis_restart.job_granted", 82.0), "A9", "before admissions reopened"),
    ("a step stopped after its lease", _set("drills.redis_cut_off.seconds_to_spare", [-1.0]), "A9", "before its lease"),
    ("no step stop recorded", _set("drills.redis_cut_off.step_stopped", []), "A9", "in that order"),
    ("the surviving lease revoked", _set("drills.redis_restart.training_revoked", [60.0]), "A9", "surviving lease"),
    ("the job granted while the training held the slot", _set("drills.redis_restart.job_granted", 70.0), "A9", "released its slot"),
    ("a drill whose logs were not read", _set("drills.api_killed.logs_complete", False), "A9", "not read completely"),
    ("a drill without its log flag", _drop("drills.state_lost.logs_complete"), "A9", "not read completely"),
    ("a drill marked passed but without its times", _set("drills.redis_cut_off", {"passed": True}), "A9", "redis_cut_off"),
    ("the lease the drills timed against", _drop("drills.lease_seconds"), "A9", "lease"),
    ("drills of another run", _set("drills.run_id", "d" * 32), "A9", "no drills of this run"),
    ("an operator step of another release", _set("manual.rollback.release", {"tag": "sha-" + "9" * 40}),
     "A9", "operator step rollback"),
    ("an operator step missing", _drop("manual.s3_restore"), "A9", "operator step s3_restore"),
    ("an operator step without what was observed", _set("manual.reboot.detail", " "), "A9", "operator step reboot"),
    # A8: no forbidden event, counted in logs that saw the run
    ("empty admission evidence", _set("run.admission_events", {}), "A8", "not counted"),
    ("one admission event not counted", _drop("run.admission_events.admission_stop_overdue"), "A8", "not counted"),
    ("no admissions in the logs (a count of 0 proves nothing)", _set("run.admissions_granted", 0), "A8", "proves nothing"),
    ("a revocation during the run", _set("run.admission_events.admission_revoked", 1), "A8", "admission events"),
    # A5: every operation's ratio, a probe that ran
    *[(f"the {op} ratio missing", lambda e, op=op: _phase(e, "heavy: concurrency")["active_ratios"].pop(op), "A5",
       f"{op}: active ratio None") for op in acceptance.REQUIRED_RATIOS],
    ("a ratio that is not a number", lambda e: _phase(e, "heavy: concurrency")["active_ratios"].update(upload="1.2"),
     "A5", "upload"),
    ("/health barely probed", _set("report.health.probes", 3), "A5", "probed 3 times"),
    ("/health probes not counted", _drop("report.health.probes"), "A5", "probed None times"),
    # A0: telemetry, counters, coverage, logs, binding
    ("swap counters missing from the samples", lambda e: [h.pop("swap_in_pages") for h in e["hosts"]], "A0", "swap counters"),
    ("no host samples in the run", _set("hosts", []), "A0", "do not cover the measured run"),
    ("host samples for half the run", lambda e: e.update(hosts=e["hosts"][:50]), "A0", "do not cover the measured run"),
    ("a ten-second gap in the host samples", lambda e: e.update(hosts=[h for h in e["hosts"] if not 1060 < h["t"] < 1071]),
     "A0", "do not cover the measured run"),
    ("the run's end not recorded", _drop("run.until"), "A0", "start and end"),
    ("the logs not read", _set("run.logs.ok", False), "A0", "logs were not read"),
    ("malformed log records", _set("run.logs.malformed", 3), "A0", "malformed"),
    ("no log records at all", _set("run.logs.records", 0), "A0", "logs were not read"),
    ("the kernel log not read", _set("run.kernel_readable", False), "A0", "kernel log"),
    ("the benchmark's telemetry incomplete", _set("report.telemetry.complete", False), "A0", "telemetry"),
    ("telemetry problems listed though marked complete", _set("report.telemetry.problems", ["x: no samples"]), "A0", "telemetry"),
    ("an image not pinned to a digest", _set("run.release.images.ADA_BACKEND_IMAGE", f"reg/ai-data-analyst-backend:{TAG}"),
     "A0", "ADA_BACKEND_IMAGE"),
    ("another release running at the end", _set("run.release_at_end.running.worker", "reg/backend:sha-9@" + D), "A0", "release at the end"),
    ("report.json not the one measured", lambda e: e["files"].update({"report.json": "f" * 64}), "A0", "report.json"),
    ("the measured files not recorded", _drop("run.files"), "A0", "checksum"),
    ("no run id", _drop("run.run_id"), "A0", "run id"),
    # A2: every source read
    ("Docker's events not recorded", _drop("run.docker_events"), "A2", "not recorded"),
    ("the host event log unreadable", _set("run.host_events_readable", False), "A2", "not recorded"),
    ("restarts not recorded", _drop("report.restarts"), "A2", "restarts not recorded"),
    ("an out-of-memory kill", _set("run.docker_events", ["t ada-event docker_oom api"]), "A2", "out-of-memory"),
    # A6, A7
    ("the connection probe never answered", _set("report.postgres_connections.answered", 0), "A6", "answered 0 of 20"),
    ("the connection probe never polled", _drop("report.postgres_connections.polls"), "A6", "answered 20 of None"),
    ("MLflow's check missing", _set("report.criteria", {}), "A7", "MLflow"),
]  # fmt: skip


@pytest.mark.parametrize(("case", "corrupt", "criterion", "reason"), CODEX_COUNTEREXAMPLES,
                         ids=[c[0] for c in CODEX_COUNTEREXAMPLES])  # fmt: skip
def test_each_counterexample_of_the_review_now_fails(case: str, corrupt: Any, criterion: str, reason: str) -> None:
    e = _evidence()
    corrupt(e)

    result = _evaluate(e)

    assert not result["passed"], case
    assert criterion in result["why"], (case, result["why"])
    assert any(reason in why for why in result["why"][criterion]), (case, result["why"][criterion])


@pytest.mark.parametrize(("case", "corrupt", "criterion", "reason"), THIRD_REVIEW_COUNTEREXAMPLES,
                         ids=[c[0] for c in THIRD_REVIEW_COUNTEREXAMPLES])  # fmt: skip
def test_each_counterexample_of_the_third_review_now_fails(case: str, corrupt: Any, criterion: str, reason: str) -> None:
    e = _evidence()
    corrupt(e)

    result = _evaluate(e)

    assert not result["passed"], case
    assert criterion in result["why"], (case, result["why"])
    assert any(reason in why for why in result["why"][criterion]), (case, result["why"][criterion])


def test_ninety_identical_samples_at_1015_in_a_100_second_run_measure_nothing() -> None:
    e = _evidence()
    e["hosts"] = _hosts_at([1015.0] * 90)

    result = _evaluate(e)

    assert {"A0", "A3", "A4"} <= set(_failed(result))
    assert any("89 host samples repeat or go back in time" in why for why in result["why"]["A0"])
    assert "available memory not measured (the host telemetry is not valid evidence)" in result["why"]["A3"]
    assert result["measured"]["min_available_mib"] is None and result["measured"]["max_swap_in_mib_per_second"] is None


def test_null_and_string_entries_alongside_all_17_phases_fail() -> None:
    e = _evidence()
    e["report"]["phases"] += [None, "heavy: combined maximum"]

    result = _evaluate(e)

    assert "A1" in _failed(result)
    assert "workload entry 17 is null, not a phase" in result["why"]["A1"]
    assert 'workload entry 18 is "heavy: combined maximum", not a phase' in result["why"]["A1"]
    assert any("19 entries for 17 phases" in why for why in result["why"]["A1"])


@pytest.mark.parametrize("key", ["oom_events", "restarts", "oom_killed"])
@pytest.mark.parametrize("value", [None, 0, False, [], "none", {"api": 0}])
def test_null_or_wrongly_typed_counters_fail(key: str, value: Any) -> None:
    e = _evidence()
    e["report"][key] = value

    result = _evaluate(e)

    assert "A2" in _failed(result) and any(f"{key} not recorded" in why for why in result["why"]["A2"])


def test_the_release_s_model_load_limit_is_what_is_tested_never_two() -> None:
    four = _evidence()
    _everywhere(ML_MAX_MODEL_LOADS=4)(four)
    _overlap("model_loads_wanted", 4)(four)
    _overlap("model_loads_peak_in_window", 4)(four)
    one = _evidence()
    _everywhere(ML_MAX_MODEL_LOADS=1)(one)

    assert _evaluate(four)["passed"], _evaluate(four)["why"]
    assert any("asked for 2 model loads at once; the release allows 1" in why for why in _evaluate(one)["why"]["A1"])


def test_a_swap_in_rate_needs_a_real_pair_of_samples() -> None:
    series = _hosts()
    assert acceptance._swap_in_rate(series[:5]) is None  # 4 s apart at most: no 5-10 s pair
    assert acceptance._swap_in_rate(series[:6]) == 0.0  # 5 s apart: measured, and nothing swapped in


def test_the_capacity_bounds_are_the_applications() -> None:
    config = (Path(__file__).resolve().parents[3] / "backend" / "app" / "core" / "config.py").read_text()
    for name, (low, high) in acceptance.CAPACITY_SETTINGS.items():
        field = next(line for line in config.splitlines() if line.strip().startswith(f"{name.lower()}:"))
        assert f"ge={low}" in field and f"le={high}" in field, (name, field)


def test_the_settings_script_reads_the_applications_own_settings() -> None:
    # What runtime_configuration() runs in the api and worker containers, here on the release's code.
    import subprocess

    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "ADMISSION_QUERY_SLOTS": "3", "ML_MAX_MODEL_LOADS": "4",
           # the three settings without a default: placeholders, nothing connects here
           "DATABASE_URL": "postgresql+psycopg://user:placeholder@localhost/none", "JWT_SECRET": "p" * 64,
           "AWS_S3_BUCKET": "placeholder", "ADMISSION_STORE": "memory"}  # fmt: skip
    result = subprocess.run([sys.executable, "-c", acceptance.SETTINGS_SCRIPT], capture_output=True, text=True,
                            cwd=Path(__file__).resolve().parents[3] / "backend", env=env, timeout=60)  # fmt: skip

    assert result.returncode == 0, result.stderr[-500:]
    assert json.loads(result.stdout) == {"ADMISSION_UPLOAD_SLOTS": 1, "ADMISSION_QUERY_SLOTS": 3,
                                         "ADMISSION_TRAINING_SLOTS": 1, "ML_MAX_MODEL_LOADS": 4,
                                         "ADMISSION_LEASE_SECONDS": 30}  # fmt: skip


@pytest.mark.parametrize("name", ["acceptance-run.json", "report.json"])
def test_nan_or_infinity_in_a_file_is_not_json_and_fails(tmp_path: Path, name: str) -> None:
    _write(tmp_path, _evidence())
    path = tmp_path / name
    path.write_text(path.read_text().replace('"since": 1000.0', '"since": NaN').replace('"p95_ms": 120.0', '"p95_ms": Infinity'))
    (tmp_path / "samples.jsonl").write_text((tmp_path / "samples.jsonl").read_text().replace('"t": 1050.0', '"t": NaN'))

    assert acceptance.cmd_evaluate(argparse.Namespace(out=str(tmp_path))) == 1
    result = json.loads((tmp_path / "acceptance.json").read_text())
    assert "samples.jsonl has 1 malformed lines" in result["why"]["A0"]


@pytest.mark.parametrize(("case", "corrupt", "criterion", "reason"), CORRUPTIONS, ids=[c[0] for c in CORRUPTIONS])
def test_omitted_or_corrupted_evidence_fails_for_its_reason(case: str, corrupt: Any, criterion: str, reason: str) -> None:
    e = _evidence()
    corrupt(e)

    result = _evaluate(e)

    assert not result["passed"], case
    assert criterion in result["why"], (case, result["why"])
    assert any(reason in why for why in result["why"][criterion]), (case, result["why"][criterion])


def test_a_provoked_server_busy_is_accepted_only_as_recorded() -> None:
    e = _evidence()
    e["run"]["http_5xx"] = [{"status": 503, "path": "/api/v1/datasets/upload", "request_id": "busy-1"}]
    e["run"]["provoked_busy"] = {"busy-1": "SERVER_BUSY"}

    assert _evaluate(e)["passed"]


def test_a_replacement_right_at_the_lease_expiry_passes() -> None:
    e = _evidence()
    e["drills"]["api_killed"]["job_granted"] = 228.6  # within the clock tolerance of the expiry (229.0)

    assert _evaluate(e)["passed"], _evaluate(e)["why"]


# --- the sampler: an unreadable counter is null, never 0 --------------------------------------------


def _sampler_host(meminfo: str, vmstat: str) -> dict[str, Any]:
    source = mb.SAMPLER_SOURCE
    start = source.index("def host():")
    end = source.index("\ndef ", start + 1)
    files = {"/proc/meminfo": meminfo, "/proc/vmstat": vmstat}
    namespace: dict[str, Any] = {"read": lambda path: files.get(path, "")}
    exec(source[start:end], namespace)  # noqa: S102 - the sampler's own function, on fake files
    return dict(namespace["host"]())


MEMINFO = "MemTotal: 4026532 kB\nMemAvailable: 2048000 kB\nSwapTotal: 1048572 kB\nSwapFree: 1048572 kB\n"


def test_the_sampler_reads_its_counters() -> None:
    sample = _sampler_host(MEMINFO, "pgpgin 1\npswpin 12\npswpout 34\n")

    assert sample == {"total": 4026532 * 1024, "available": 2048000 * 1024, "swap_total": 1048572 * 1024,
                      "swap_free": 1048572 * 1024, "swap_in_pages": 12, "swap_out_pages": 34}  # fmt: skip


@pytest.mark.parametrize("vmstat", ["", "pgpgin 1\n", "pswpin x\npswpout 3\n", "pswpin\n"])
def test_an_unreadable_or_unparsable_vmstat_is_missing_evidence_not_zero(vmstat: str) -> None:
    sample = _sampler_host(MEMINFO, vmstat)

    assert sample["swap_in_pages"] is None
    problems = mb.telemetry({"cgroup": "v2"}, [], [{"t": 1.0, **sample}], [], [], 0.0, 1.0)["problems"]
    assert any("without every memory and swap counter" in p for p in problems)


def test_an_unreadable_meminfo_is_missing_evidence_not_zero() -> None:
    sample = _sampler_host("", "pswpin 1\npswpout 1\n")

    assert sample["available"] is None and sample["total"] is None


# --- the files themselves: missing or broken files are missing evidence ----------------------------


def _write(out: Path, e: dict[str, Any]) -> None:
    (out / "report.json").write_text(json.dumps(e["report"]))
    (out / "samples.jsonl").write_text("".join(json.dumps(h) + "\n" for h in e["hosts"]))
    e["run"]["files"] = {name: acceptance._sha256(out / name) for name in ("report.json", "samples.jsonl")}
    for name, key in (("acceptance-run.json", "run"), ("acceptance-browser.json", "browser"),
                      ("acceptance-drills.json", "drills"), ("acceptance-manual.json", "manual")):  # fmt: skip
        (out / name).write_text(json.dumps(e[key]))


def test_the_folder_of_a_complete_run_passes_and_a_broken_file_fails(tmp_path: Path) -> None:
    _write(tmp_path, _evidence())
    assert acceptance.cmd_evaluate(argparse.Namespace(out=str(tmp_path))) == 0

    (tmp_path / "acceptance-drills.json").write_text('{"run_id": "trunc')  # a cut-off file
    assert acceptance.cmd_evaluate(argparse.Namespace(out=str(tmp_path))) == 1
    result = json.loads((tmp_path / "acceptance.json").read_text())
    assert "no drills of this run and release" in result["why"]["A9"]


def test_samples_edited_after_the_run_fail(tmp_path: Path) -> None:
    _write(tmp_path, _evidence())
    with (tmp_path / "samples.jsonl").open("a") as samples:
        samples.write(json.dumps({**_hosts()[0], "t": 1050.5, "available": 999 * MIB}) + "\n")

    assert acceptance.cmd_evaluate(argparse.Namespace(out=str(tmp_path))) == 1
    assert "samples.jsonl" in " ".join(json.loads((tmp_path / "acceptance.json").read_text())["why"]["A0"])
