"""
Request validation.
"""

from typing import Literal

from pydantic import BaseModel, Field


class SearchQuery(BaseModel):
    q: str = Field(default="", max_length=1000)
    limit: int = Field(default=50, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)
    document_type: str | None = None
    sender: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    sort_by: Literal["relevance", "date", "filename", "last_updated", "document_type"] = "relevance"
    sort_order: Literal["asc", "desc"] = "desc"
