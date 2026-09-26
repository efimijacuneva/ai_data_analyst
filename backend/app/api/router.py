"""Versioned API router: every /api/v1 route module is registered here."""

from fastapi import APIRouter

from app.api.routes import analysis, auth, datasets, models, workflow

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(auth.router)
api_v1_router.include_router(datasets.router)
api_v1_router.include_router(analysis.router)
api_v1_router.include_router(workflow.router)
api_v1_router.include_router(models.router)
