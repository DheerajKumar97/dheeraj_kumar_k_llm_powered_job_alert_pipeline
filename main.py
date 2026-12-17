"""Entrypoint for the Job Alert CLI and GitHub Actions workflow."""

from __future__ import annotations

from job_alert.config import Config
from job_alert.pipeline import run_pipeline


def main() -> None:
    """Load environment configuration and execute the Job Alert pipeline."""
    run_pipeline(Config.from_env())


if __name__ == "__main__":
    main()
