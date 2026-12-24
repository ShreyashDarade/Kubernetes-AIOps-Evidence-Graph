"""ASGI entry point used by the Dockerfile and docker-compose (`uvicorn src.main:app`)."""
from src.services.ingestion.main import app

__all__ = ["app"]
