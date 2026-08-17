"""Data shapes for v6's own geocoding core.

Copied from v5-chatbot/backend/models.py rather than imported, so v6 has no
runtime dependency on the v5 project. Only the two shapes the geocoding core
actually returns are kept — v5 has several more models (ride state, tool
events, evidence records) that belong to its conversational agent, not to
address resolution.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class Coordinates(BaseModel):
    lat: float
    lng: float


class PlaceCandidate(BaseModel):
    id: str
    title: str
    address: str
    coordinates: Coordinates
    source: Literal["digikala", "neshan", "parsimap"] = "digikala"
    kind: str = ""
    score: float = 0.0
    distance_m: float | None = Field(default=None, alias="distanceM")

    model_config = {"populate_by_name": True}
