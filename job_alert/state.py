"""State persistence and slot deduplication for Job Alert."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from typing import Any, Optional

from job_alert.config import IST


def compute_slot(now_ist: datetime) -> str:
    """Return the morning/evening slot identifier for an IST timestamp.

    Morning slot covers 06:00-17:59 IST (YYYY-MM-DD-AM).
    Evening slot covers 18:00-05:59 IST next day (YYYY-MM-DD-PM).
    """
    local = now_ist.astimezone(IST) if now_ist.tzinfo else now_ist.replace(tzinfo=IST)
    shifted = local - timedelta(hours=6)
    return f"{shifted.date()}-{'AM' if shifted.hour < 12 else 'PM'}"


def _make_tavily_key(
    query: str,
    domains: Optional[list[str]],
    time_range: Optional[str] = None,
) -> str:
    norm_query = " ".join(query.strip().lower().split())
    norm_domains = ",".join(sorted(d.strip().lower() for d in (domains or []) if d and d.strip()))
    norm_tr = (time_range or "").strip().lower()
    return f"{norm_domains}|{norm_tr}||{norm_query}"


class StateStore:
    """JSON-backed cache for company profiles, job matches, Tavily results, and slots."""

    def __init__(self, path: str | Path = "state.json") -> None:
        self.path = Path(path)
        self.data: dict[str, Any] = self._empty_state()

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "companies": {},
            "matches": {},
            "tavily_cache": {},
            "classifications": {},
            "last_sent": None,
        }

    def load(self) -> None:
        """Load state from disk, falling back cleanly if missing or corrupted."""
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
        except (OSError, ValueError):
            self.data = self._empty_state()
            return

        if not isinstance(loaded, dict):
            self.data = self._empty_state()
            return

        state = self._empty_state()
        if isinstance(loaded.get("companies"), dict):
            state["companies"] = loaded["companies"]
        if isinstance(loaded.get("matches"), dict):
            state["matches"] = loaded["matches"]
        if isinstance(loaded.get("tavily_cache"), dict):
            state["tavily_cache"] = loaded["tavily_cache"]
        if isinstance(loaded.get("classifications"), dict):
            state["classifications"] = loaded["classifications"]
        if isinstance(loaded.get("last_sent"), str) or loaded.get("last_sent") is None:
            state["last_sent"] = loaded.get("last_sent")
        self.data = state

    @staticmethod
    def _prune_entries(entries: dict[str, Any], cutoff: datetime) -> dict[str, Any]:
        pruned: dict[str, Any] = {}
        for key, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            ts_raw = entry.get("at")
            if not isinstance(ts_raw, str):
                continue
            try:
                ts = datetime.fromisoformat(ts_raw)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=IST)
                if ts.astimezone(IST) >= cutoff:
                    pruned[key] = entry
            except ValueError:
                continue
        return pruned

    def save(self, now: Optional[datetime] = None) -> None:
        """Prune stale cache entries (>14 days) and write state atomically."""
        ref_now = (now.astimezone(IST) if now and now.tzinfo else now.replace(tzinfo=IST)) if now else datetime.now(IST)
        cutoff = ref_now - timedelta(days=14)
        self.data["tavily_cache"] = self._prune_entries(
            self.data.get("tavily_cache", {}), cutoff
        )
        self.data["classifications"] = self._prune_entries(
            self.data.get("classifications", {}), cutoff
        )

        if self.path.parent and str(self.path.parent) != ".":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(self.data, fh, indent=2, ensure_ascii=False)
        os.replace(tmp_path, self.path)

    @property
    def last_sent(self) -> Optional[str]:
        """Return the last successfully sent slot identifier."""
        return self.data.get("last_sent")

    @last_sent.setter
    def last_sent(self, slot: Optional[str]) -> None:
        self.data["last_sent"] = slot

    def get_company(self, name: str) -> dict[str, str]:
        """Return a copy of the cached company profile dict."""
        cached = self.data["companies"].get(name, {})
        return dict(cached) if isinstance(cached, dict) else {}

    def set_company(self, name: str, profile: dict[str, str]) -> None:
        """Persist a company profile dict."""
        self.data["companies"][name] = dict(profile)

    def get_match(
        self,
        job_url: str,
        now: datetime,
        negative_ttl_hours: int = 12,
    ) -> Optional[dict[str, str]]:
        """Return cached match links if positive or within negative cache TTL."""
        entry = self.data["matches"].get(job_url)
        if not isinstance(entry, dict):
            return None
        links = entry.get("links")
        if not isinstance(links, dict):
            return None
        if links:
            return dict(links)
        at_raw = entry.get("at")
        if not isinstance(at_raw, str):
            return None
        try:
            at_dt = datetime.fromisoformat(at_raw)
        except ValueError:
            return None
        if at_dt.tzinfo is None:
            at_dt = at_dt.replace(tzinfo=IST)
        ref = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        if ref - at_dt.astimezone(IST) < timedelta(hours=negative_ttl_hours):
            return {}
        return None

    def set_match(self, job_url: str, links: dict[str, str], now: datetime) -> None:
        """Store confirmed LinkedIn/Naukri links for an official job URL."""
        ref = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        self.data["matches"][job_url] = {
            "links": dict(links),
            "at": ref.isoformat(),
        }

    def get_tavily_cache(
        self,
        query: str,
        domains: Optional[list[str]],
        now: datetime,
        ttl_hours: int = 12,
        time_range: Optional[str] = None,
    ) -> Optional[list[dict[str, Any]]]:
        """Return cached Tavily search results if present and within TTL."""
        key = _make_tavily_key(query, domains, time_range=time_range)
        entry = self.data["tavily_cache"].get(key)
        if not isinstance(entry, dict):
            return None
        at_raw = entry.get("at")
        results = entry.get("results")
        if not isinstance(at_raw, str) or not isinstance(results, list):
            return None
        try:
            at_dt = datetime.fromisoformat(at_raw)
        except ValueError:
            return None
        if at_dt.tzinfo is None:
            at_dt = at_dt.replace(tzinfo=IST)
        ref = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        if ref - at_dt.astimezone(IST) < timedelta(hours=ttl_hours):
            return list(results)
        return None

    def set_tavily_cache(
        self,
        query: str,
        domains: Optional[list[str]],
        results: list[dict[str, Any]],
        now: datetime,
        time_range: Optional[str] = None,
    ) -> None:
        """Cache Tavily search results under normalized query and domain list."""
        key = _make_tavily_key(query, domains, time_range=time_range)
        ref = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        self.data["tavily_cache"][key] = {
            "results": list(results),
            "at": ref.isoformat(),
        }

    def get_classification(
        self,
        job_url: str,
        now: datetime,
        ttl_days: int = 7,
    ) -> Optional[dict[str, Any]]:
        """Return cached OpenAI classification result if within TTL."""
        entry = self.data["classifications"].get(job_url)
        if not isinstance(entry, dict):
            return None
        at_raw = entry.get("at")
        result = entry.get("result")
        if not isinstance(at_raw, str) or not isinstance(result, dict):
            return None
        try:
            at_dt = datetime.fromisoformat(at_raw)
        except ValueError:
            return None
        if at_dt.tzinfo is None:
            at_dt = at_dt.replace(tzinfo=IST)
        ref = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        if ref - at_dt.astimezone(IST) < timedelta(days=ttl_days):
            return dict(result)
        return None

    def set_classification(
        self,
        job_url: str,
        result: dict[str, Any],
        now: datetime,
    ) -> None:
        """Cache OpenAI classification result keyed by job URL."""
        ref = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        self.data["classifications"][job_url] = {
            "result": dict(result),
            "at": ref.isoformat(),
        }
