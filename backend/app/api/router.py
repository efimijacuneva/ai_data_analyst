"""Versioned API router: every /api/v1 route module is registered here."""

from fastapi import APIRouter

from app.api.routes import auth, datasets

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(auth.router)
api_v1_router.include_router(datasets.router)
