"""Model artifacts: MLflow model format, skops serialisation, integrity-checked loading.

Saving uses ``mlflow.sklearn.save_model`` (an MLflow model directory with an
``MLmodel`` file and a signature), with ``serialization_format="skops"`` instead of
pickle. Loading does **not** trust anything stored with the artifact:

1. the model file's SHA-256 must equal the hash recorded in PostgreSQL at training time
   (a replaced or modified artifact is refused);
2. it is read with ``skops.io.load`` and *our* allowlist of types (``TRUSTED_TYPES``),
   never with pickle, so loading cannot execute arbitrary code;
3. the loaded object must be a scikit-learn ``Pipeline``.

No input example is stored (it would copy dataset rows into MLflow); the signature
records column names and types only. Requirements are pinned explicitly, which also
stops MLflow from inspecting the environment.
"""

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import mlflow.sklearn
import pandas as pd
import sklearn
import skops.io
from mlflow.models import infer_signature
from sklearn.pipeline import Pipeline

from app.services.ml.errors import MLResourceLimitError, ModelArtifactError

MODEL_FILE = "model.skops"
# Non-estimator types our pipelines contain (tree structures, dtype objects). Standard
# scikit-learn estimators/transformers are trusted by skops itself.
TRUSTED_TYPES = [
    "numpy.dtype",
    "sklearn.tree._tree.Tree",
    "sklearn.ensemble._hist_gradient_boosting.predictor.TreePredictor",
]
SIGNATURE_ROWS = 20


@dataclass(frozen=True)
class SavedModel:
    directory: Path
    sha256: str
    size_bytes: int


def save_model(
    pipeline: Any, features: pd.DataFrame, directory: Path, *, max_bytes: int
) -> SavedModel:
    sample = features.head(SIGNATURE_ROWS)
    signature = infer_signature(sample, pipeline.predict(sample))
    mlflow.sklearn.save_model(
        pipeline,
        str(directory),
        serialization_format="skops",
        skops_trusted_types=TRUSTED_TYPES,
        signature=signature,
        pip_requirements=[
            f"scikit-learn=={sklearn.__version__}",
            f"skops=={skops.__version__}",
            f"pandas=={pd.__version__}",
        ],
    )
    size = sum(p.stat().st_size for p in directory.rglob("*") if p.is_file())
    if size > max_bytes:
        raise MLResourceLimitError(
            f"The trained model is {size / 1_048_576:.1f} MB; the limit is "
            f"{max_bytes / 1_048_576:.0f} MB.",
            code="ML_MODEL_TOO_LARGE",
        )
    return SavedModel(
        directory=directory, sha256=file_sha256(directory / MODEL_FILE), size_bytes=size
    )


def load_model(directory: Path, *, expected_sha256: str) -> Pipeline:
    path = directory / MODEL_FILE
    if not path.is_file():
        raise ModelArtifactError()
    if file_sha256(path) != expected_sha256:
        raise ModelArtifactError(
            "The stored model failed its integrity check.", code="MODEL_ARTIFACT_INTEGRITY"
        )
    try:
        model = skops.io.load(path, trusted=TRUSTED_TYPES)
    except Exception as exc:  # untrusted type, corrupt file, version mismatch
        raise ModelArtifactError() from exc
    if not isinstance(model, Pipeline):
        raise ModelArtifactError()
    return model


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
