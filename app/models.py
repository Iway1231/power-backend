from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class GroupSchedule(BaseModel):
    status: Literal["ON", "OFF", "UNKNOWN"]
    outages: List[str] = Field(default_factory=list)
    # Some hours could not be read, so there may be more outages than listed.
    incomplete: bool = False


class PowerStatus(BaseModel):
    city: str
    operator: str
    type: str
    message: Optional[str] = None
    intervals: Optional[List[dict]] = None
    groups: Optional[Dict[str, GroupSchedule]] = None
    date: Optional[str] = None
    updatedAt: Optional[str] = None
    # When and why a post changed the schedule: published_at, reason, cancelled.
    change: Optional[dict] = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
