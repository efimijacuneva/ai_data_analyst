"""Generate sample_data/student_performance.csv: synthetic, seeded, standard library only.

Same columns as the public "Student Performance" dataset, generated from a known linear
relationship plus noise, so every expected value in the evaluation set can be recomputed
independently. Deliberate data-quality issues exercise missing-value behaviour:

* ``Extracurricular Activities`` is missing for students with 9 study hours and previous
  scores of 93 or more: a small group with the highest average Performance Index, the
  trap a "which group is highest?" question must not fall into;
* ``Sleep Hours`` is missing for every 50th student.

Usage: python scripts/generate_student_performance.py [output.csv]
"""

import csv
import random
import sys
from pathlib import Path

ROWS = 1000
SEED = 42
COLUMNS = [
    "Hours Studied",
    "Previous Scores",
    "Extracurricular Activities",
    "Sleep Hours",
    "Sample Question Papers Practiced",
    "Performance Index",
]


def generate(rows: int = ROWS, seed: int = SEED) -> list[list[object]]:
    rng = random.Random(seed)  # noqa: S311 - reproducible sample data, not security
    data: list[list[object]] = []
    for index in range(rows):
        hours = rng.randint(1, 9)
        previous = rng.randint(40, 99)
        extra = rng.choice(["Yes", "No"])
        sleep = rng.randint(4, 9)
        papers = rng.randint(0, 9)
        score = (
            -34
            + 2.85 * hours
            + 1.02 * previous
            + 0.6 * (extra == "Yes")
            + 0.48 * sleep
            + 0.19 * papers
            + rng.gauss(0, 2)
        )
        performance = float(min(100, max(10, round(score))))
        extra_value: object = "" if hours == 9 and previous >= 93 else extra
        sleep_value: object = "" if index % 50 == 49 else sleep
        data.append([hours, previous, extra_value, sleep_value, papers, performance])
    return data


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else root / "sample_data/student_performance.csv"
    with output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(COLUMNS)
        writer.writerows(generate())
    print(f"wrote {ROWS} rows to {output}")


if __name__ == "__main__":
    main()
