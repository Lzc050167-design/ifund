"""Validate model output before replacing a saved analysis."""
from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class AnalysisResult(BaseModel):
    """Only bounded, structured analysis fields may be persisted."""
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    verdict: str = Field(min_length=1, max_length=2000)
    rating: int = Field(ge=0, le=3)
    recommend: int = Field(ge=0, le=1)
    skill_score: int = Field(ge=0, le=100)
    luck_verdict: Literal['solid', 'mixed', 'luck']
    concentration: Literal['single_bet', 'focused', 'diversified']
    confidence: Literal['high', 'medium', 'low']
    manager: str | None = None
    skill_reason: str | None = None
    concentration_reason: str | None = None
    fund_kind: Literal['subjective', 'rotation', 'sector'] | None = None
    hard_thesis: str | None = None
    tenure_years: float | None = Field(default=None, ge=0, le=100)
    is_original: int | None = Field(default=None, ge=0, le=1)
    is_comanaged: int | None = Field(default=None, ge=0, le=1)
    scale_risk: Literal['tiny', 'small', 'ok', 'large'] | None = None
    style_stability: Literal['stable', 'volatile', 'unproven'] | None = None
    turnover_note: str | None = None
    tags: list[str] = Field(default_factory=list, max_length=30)
    model: str | None = None
    data_basis: str | None = None
