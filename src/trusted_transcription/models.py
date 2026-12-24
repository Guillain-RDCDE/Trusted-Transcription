"""Data models shared across the pipeline."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class Severity(str, Enum):
    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"


class Segment(BaseModel):
    start: float = Field(description="Start time in seconds")
    end: float = Field(description="End time in seconds")
    text: str
    confidence: float | None = None
    language: str | None = None


class HallucinationFlag(BaseModel):
    detector: str = Field(description="Which detector fired")
    severity: Severity
    segment_index: int
    reason: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class TranscriptResult(BaseModel):
    segments: list[Segment]
    flags: list[HallucinationFlag] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class RepairAction(BaseModel):
    segment_index: int
    original_text: str
    repaired_text: str
    action: Literal["delete", "replace", "keep"]
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str


class RepairResult(BaseModel):
    actions: list[RepairAction]
    cost_usd: float = 0.0
    model: str = ""
    declined: bool = Field(
        default=False,
        description="True if the LLM decided the transcript is better left untouched",
    )


class PipelineReport(BaseModel):
    transcript: TranscriptResult
    repairs: RepairResult | None = None
    initial_flags: list[HallucinationFlag] = Field(
        default_factory=list,
        description=(
            "Flags raised before the repair. Their segment indices, like those of the "
            "repair actions, refer to the transcript before the repair"
        ),
    )
    scores: dict[str, Any] = Field(default_factory=dict)
    cost_usd: float = 0.0
    duration_sec: float = 0.0
