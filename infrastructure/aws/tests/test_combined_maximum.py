"""The combined maximum's measurement (scripts/memory_benchmark.py): slot intervals rebuilt from
the API's and worker's logs, how many steps held each kind of slot at once, the core window in
which the long steps (upload, training) held their slots together, how long every slot was held
at once within it, and model loads in it. Concurrent requests whose slots never overlapped are
not an overlap."""

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
import memory_benchmark as mb  # noqa: E402

EXPECTED = {"upload": 1, "query": 2, "training": 1}


def _record(message: str, t: float, key: str, job: bool = False, **extra: Any) -> dict[str, Any]:
    from datetime import UTC, datetime

    stamp = datetime.fromtimestamp(t, UTC).isoformat()
    ident = {"job_id": key, "request_id": "submission"} if job else {"request_id": key}
    return {"message": message, "timestamp": stamp, **ident, **extra}


def _slot(key: str, start: float, end: float, job: bool = False) -> list[dict[str, Any]]:
    return [_record("admission_granted", start, key, job), _record("admission_released", end, key, job)]


def test_intervals_come_from_grant_and_release_and_a_job_is_known_by_its_id() -> None:
    records = [*_slot("up", 100, 300), *_slot("job-1", 140, 170, job=True), _record("request_completed", 120, "up")]

    spans, missing = mb.admission_intervals(records, {"up": "upload", "job-1": "training"})

    assert spans == {"upload": [[100.0, 300.0]], "training": [[140.0, 170.0]]} and missing == []


def test_a_grant_without_its_release_is_an_incomplete_measurement() -> None:
    spans, missing = mb.admission_intervals([_record("admission_granted", 100, "q1")], {"q1": "query", "q2": "query"})

    assert spans == {"query": []} and missing == ["q1", "q2"]


def test_the_core_window_and_every_slot_held_within_it() -> None:
    spans = {"upload": [[100, 300]], "training": [[110, 140]], "query": [[105, 125], [106, 126], [125, 145], [126, 150]]}

    found = mb.occupancy(spans, EXPECTED)

    assert found["peaks"] == EXPECTED
    assert found["window"] == [110, 140] and found["core_seconds"] == 30.0 and found["full_seconds"] == 30.0


def test_back_to_back_queries_are_summed_across_their_short_gaps() -> None:
    # Two paced loops: each query holds its slot 1 s, then 0.25 s pass before the next one.
    queries = [[110 + i * 1.25 + d, 111 + i * 1.25 + d] for i in range(20) for d in (0.0, 0.05)]
    spans = {"upload": [[100, 300]], "training": [[110, 140]], "query": queries}

    found = mb.occupancy(spans, EXPECTED)

    assert found["core_seconds"] == 30.0
    assert 18.0 <= found["full_seconds"] <= 20.0  # 20 queries x 0.95 s with both slots held


def test_requests_at_the_same_time_that_never_hold_their_slots_together_are_no_overlap() -> None:
    # The old check's weakness: every request succeeded "concurrently", but the queries held
    # their slots before the training was admitted.
    spans = {"upload": [[100, 300]], "query": [[101, 102], [101, 102.5]], "training": [[110, 140]]}

    found = mb.occupancy(spans, EXPECTED)

    assert found["full_seconds"] == 0.0 and found["core_seconds"] == 30.0
    assert found["peaks"] == {"upload": 1, "query": 2, "training": 1}  # peaks alone would have passed


def test_one_query_slot_of_two_is_not_full_occupancy() -> None:
    spans = {"upload": [[100, 300]], "query": [[100, 300]], "training": [[110, 140]]}

    assert mb.occupancy(spans, EXPECTED)["full_seconds"] == 0.0


def test_a_training_that_never_ran_beside_the_upload_has_no_core_window() -> None:
    spans = {"upload": [[100, 200]], "query": [[100, 300], [100, 300]], "training": [[210, 240]]}

    found = mb.occupancy(spans, EXPECTED)

    assert found["window"] == [] and found["core_seconds"] == 0.0 and found["full_seconds"] == 0.0


def test_model_loads_and_their_overlap() -> None:
    records = [_record("ml_model_loaded", 120.0, "p1", load_seconds=2.0), _record("ml_model_loaded", 121.0, "p2", load_seconds=2.5),
               _record("ml_model_loaded", 130.0, "p3", load_seconds=0.5), _record("ml_model_loaded", 125.0, "other", load_seconds=9)]  # fmt: skip

    loads = mb.load_intervals(records, {"p1", "p2", "p3"})

    assert loads == [[118.0, 120.0], [118.5, 121.0], [129.5, 130.0]]
    assert mb._peak(loads) == 2
