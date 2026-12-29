"""Typed data structures shared by the audit-science modules."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TypedDict


class Location(TypedDict):
    file: str
    line: int
    raw: str


@dataclass(frozen=True)
class FindingRecord:
    """One finding as returned by findings.list, flattened with its paper metadata."""

    id: int
    paper_key: str
    pmcid: str | None
    doi_normalized: str | None
    paper_title: str
    finding_title: str
    summary: str
    issue_type: str
    severity: str
    conclusion_impact: str
    impact_grade: str
    impact_score: float | None
    finding_url: str
    created_at: str | None
    journal: str
    field: str
    year: int | None
    citations: int | None
    has_correction: bool
    has_expression_of_concern: bool
    is_retracted: bool
    pubpeer_url: str | None


@dataclass(frozen=True)
class StatsOverview:
    total_papers: int
    confirmed_findings: int


@dataclass(frozen=True)
class FindingsPage:
    items: list[FindingRecord]
    total: int
    page: int
    page_size: int
    total_pages: int


@dataclass(frozen=True)
class SyncState:
    coverage: str
    snapshot_as_of: str | None
    last_sync_started_at: str | None
    last_sync_finished_at: str | None
    upstream_confirmed_total: int | None
    upstream_public_list_total: int | None
    local_active_total: int
    local_tombstoned_total: int


@dataclass
class IdentifierInput:
    """A DOI or PMCID collected from CLI arguments or files."""

    identifier_type: str
    raw: str
    normalized: str | None
    locations: list[Location] = field(default_factory=list)
    locations_truncated: bool = False
