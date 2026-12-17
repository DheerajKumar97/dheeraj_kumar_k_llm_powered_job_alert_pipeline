"""Runtime configuration for the Job Alert pipeline."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from typing import Optional

IST = timezone(timedelta(hours=5, minutes=30))
FORBIDDEN_MODELS = {"gpt-4o-mini"}


@dataclass(frozen=True)
class Config:
    """Configuration parsed from environment variables without reading secrets."""

    openai_model: str = "gpt-6-luna"
    role_keywords: tuple[str, ...] = ()
    tavily_budget: int = 15
    max_age_days: int = 7
    max_age_hours: int = 24
    strict_bangalore_remote: bool = True
    max_jobs_per_company: int = 5
    force: bool = False
    state_path: str = "state.json"
    companies_path: str = "companies.xlsm"
    now: Optional[datetime] = None

    def effective_now(self) -> datetime:
        """Return the configured reference timestamp in IST or current IST time."""
        if self.now is not None:
            return self.now.astimezone(IST) if self.now.tzinfo else self.now.replace(tzinfo=IST)
        return datetime.now(IST)

    @classmethod
    def from_env(cls, now: Optional[datetime] = None) -> "Config":
        """Build a Config instance from environment variables."""
        raw_model = (os.getenv("OPENAI_MODEL") or "gpt-6-luna").strip()
        if raw_model.lower() in FORBIDDEN_MODELS:
            raise ValueError(
                "Model 'gpt-4o-mini' is disallowed (API shutdown 14 Jan 2027); "
                "use 'gpt-6-luna' or another supported model."
            )

        raw_keywords = os.getenv("ROLE_KEYWORDS") or ""
        role_keywords = tuple(
            kw.strip().lower() for kw in raw_keywords.split(",") if kw.strip()
        )

        raw_budget = (os.getenv("TAVILY_BUDGET") or "15").strip()
        tavily_budget = int(raw_budget)
        if tavily_budget < 0:
            raise ValueError("TAVILY_BUDGET must be non-negative.")

        raw_force = (os.getenv("FORCE") or "").strip().lower()
        force = raw_force in {"true", "1", "yes"}
        companies_path = (os.getenv("COMPANIES_PATH") or "companies.xlsm").strip()

        raw_hours = (os.getenv("MAX_AGE_HOURS") or "24").strip()
        max_age_hours = int(raw_hours)
        if max_age_hours < 1:
            raise ValueError("MAX_AGE_HOURS must be >= 1.")

        raw_strict_loc = (os.getenv("STRICT_BANGALORE_REMOTE") or "true").strip().lower()
        strict_bangalore_remote = raw_strict_loc not in {"false", "0", "no"}

        return cls(
            openai_model=raw_model,
            role_keywords=role_keywords,
            tavily_budget=tavily_budget,
            max_age_hours=max_age_hours,
            strict_bangalore_remote=strict_bangalore_remote,
            force=force,
            companies_path=companies_path,
            now=now,
        )
