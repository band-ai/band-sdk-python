# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""The vocabulary shared by the sample reviewer and both Devin routes."""

from __future__ import annotations

REVIEWER = "devin_reviewer"
REVIEW = "review"
REVISION = "revision"
CHANGES = "CHANGES"
APPROVED = "APPROVED"
ACCEPTED_STATUS = 201
UPLOAD_STATUS = 413
RATE_STATUS = "429"
RETRY_HEADER = "Retry-After"


def marker(stage: str, tag: str) -> str:
    return f"[{stage} {tag}]"
