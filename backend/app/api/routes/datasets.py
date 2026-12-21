"""Dataset upload and management. Every route is owner-scoped via CurrentUser."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, Query, Response, UploadFile, status

from app.api.dependencies import MAX_LIST_OFFSET, CurrentUser, DatasetServiceDep, UploadRateLimit
from app.schemas.datasets import (
    DatasetDetail,
    DatasetList,
    DatasetUploadResponse,
    DatasetVersionDetail,
)
from app.schemas.errors import ErrorResponse

router = APIRouter(prefix="/datasets", tags=["datasets"])

UPLOAD_PATH = "/api/v1/datasets/upload"

OpenAPIResponses = dict[int | str, dict[str, Any]]


def _error(description: str) -> dict[str, Any]:
    return {"model": ErrorResponse, "description": description}


_AUTH: OpenAPIResponses = {401: _error("Not authenticated."), 403: _error("Account disabled.")}
_NOT_FOUND: OpenAPIResponses = {404: _error("Dataset not found (or owned by another user).")}


@router.post(
    "/upload",
    status_code=status.HTTP_201_CREATED,
    summary="Upload a CSV or XLSX file as a new dataset or a new version",
    description=(
        "Multipart upload. Omit `dataset_id` to create a dataset; pass it to add an immutable "
        "new version to one of your datasets. The file is validated (extension, content type, "
        "content sniffing, size), stored unchanged, converted to Parquet and profiled."
    ),
    responses={
        **_AUTH,
        **_NOT_FOUND,
        400: _error("Name/description sent together with dataset_id."),
        413: _error("File exceeds the upload size limit."),
        409: _error("Dataset or version quota reached (DATASET_QUOTA_REACHED, ...)."),
        415: _error("Not a supported CSV/XLSX file."),
        422: _error("Empty, malformed, or over the row/column limits."),
        429: _error("Upload rate limit reached (RATE_LIMITED); see Retry-After."),
        503: _error(
            "File storage unavailable, or every upload slot stayed busy (SERVER_BUSY, "
            "see Retry-After)."
        ),
    },
    dependencies=[UploadRateLimit],
)
def upload_dataset(
    user: CurrentUser,
    service: DatasetServiceDep,
    file: Annotated[UploadFile, File(description="A .csv (UTF-8) or .xlsx file.")],
    name: Annotated[str | None, Form(max_length=200)] = None,
    description: Annotated[str | None, Form(max_length=2000)] = None,
    dataset_id: Annotated[
        uuid.UUID | None, Form(description="Existing dataset to add a version to.")
    ] = None,
) -> DatasetUploadResponse:
    return service.upload(
        owner_id=user.id,
        source=file.file,
        filename=file.filename,
        content_type=file.content_type,
        name=name,
        description=description,
        dataset_id=dataset_id,
    )


@router.get("", summary="List your datasets", responses=_AUTH)
def list_datasets(
    user: CurrentUser,
    service: DatasetServiceDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=MAX_LIST_OFFSET)] = 0,
) -> DatasetList:
    return service.list(user.id, limit=limit, offset=offset)


@router.get(
    "/{dataset_id}",
    summary="Dataset with its versions and the latest profile",
    responses={**_AUTH, **_NOT_FOUND},
)
def get_dataset(
    dataset_id: uuid.UUID, user: CurrentUser, service: DatasetServiceDep
) -> DatasetDetail:
    return service.get(user.id, dataset_id)


@router.get(
    "/{dataset_id}/versions/{version_id}",
    summary="One dataset version: schema and profile",
    responses={**_AUTH, 404: _error("Dataset version not found (or owned by another user).")},
)
def get_dataset_version(
    dataset_id: uuid.UUID, version_id: uuid.UUID, user: CurrentUser, service: DatasetServiceDep
) -> DatasetVersionDetail:
    return service.get_version(user.id, dataset_id, version_id)


@router.delete(
    "/{dataset_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a dataset, all its versions and stored files",
    responses={**_AUTH, **_NOT_FOUND},
)
def delete_dataset(
    dataset_id: uuid.UUID, user: CurrentUser, service: DatasetServiceDep
) -> Response:
    service.delete(user.id, dataset_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
