"""Registration, login and current-user endpoints."""

from typing import Any

from fastapi import APIRouter, status

from app.api.dependencies import (
    AuthServiceDep,
    ClientAddressDep,
    CurrentUser,
    LoginThrottleDep,
    RegistrationRateLimit,
)
from app.schemas.auth import LoginRequest, RegisterRequest, TokenResponse, UserRead
from app.schemas.errors import ErrorResponse
from app.services.auth import InvalidCredentialsError, normalize_email

router = APIRouter(prefix="/auth", tags=["auth"])

OpenAPIResponses = dict[int | str, dict[str, Any]]

_UNAUTHORIZED: OpenAPIResponses = {
    401: {"model": ErrorResponse, "description": "Missing or invalid credentials."}
}
_FORBIDDEN: OpenAPIResponses = {
    403: {"model": ErrorResponse, "description": "The account is disabled."}
}
_VALIDATION: OpenAPIResponses = {
    422: {"model": ErrorResponse, "description": "Request validation failed."}
}
_RATE_LIMITED: OpenAPIResponses = {
    429: {
        "model": ErrorResponse,
        "description": "Too many attempts; the Retry-After header says when to try again.",
    }
}


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    summary="Create an account",
    responses={
        409: {"model": ErrorResponse, "description": "Email already registered."},
        **_VALIDATION,
        **_RATE_LIMITED,
    },
    dependencies=[RegistrationRateLimit],
)
def register(body: RegisterRequest, auth: AuthServiceDep) -> UserRead:
    user = auth.register(body.email, body.password)
    return UserRead.model_validate(user)


@router.post(
    "/login",
    summary="Exchange email and password for an access token",
    description="Use the returned token as `Authorization: Bearer <access_token>`.",
    responses={**_UNAUTHORIZED, **_FORBIDDEN, **_VALIDATION, **_RATE_LIMITED},
)
def login(
    body: LoginRequest,
    auth: AuthServiceDep,
    throttle: LoginThrottleDep,
    address: ClientAddressDep,
) -> TokenResponse:
    email = normalize_email(body.email)
    throttle.check(email, address)  # before the password hash: a blocked guess costs nothing
    try:
        token = auth.login(email, body.password)
    except InvalidCredentialsError:
        throttle.failed(email, address)
        raise
    throttle.succeeded(email, address)
    return TokenResponse(access_token=token.token, expires_in=token.expires_in)


@router.get(
    "/me",
    summary="The authenticated user",
    responses={**_UNAUTHORIZED, **_FORBIDDEN},
)
def me(user: CurrentUser) -> UserRead:
    return UserRead.model_validate(user)
