from __future__ import annotations

from pathlib import Path

import pytest

from audit_science import db
from audit_science.rpc import RpcClient


@pytest.mark.live
def test_live_rpc_contract_two_requests_only(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "live-contract.db")
    assert conn is not None
    try:
        client = RpcClient(conn)
        stats = client.get_stats_overview()
        assert stats.total_papers > 0
        assert stats.confirmed_findings > 0

        page = client.list_findings(page=1, page_size=10)
        assert page.page == 1
        assert page.page_size == 10
        assert page.total >= 1
        assert page.total_pages >= 1
        assert len(page.items) >= 1
        item = page.items[0]
        assert item.id > 0
        assert item.finding_title != ""
        assert item.paper_title != ""
        assert item.finding_url == f"https://audit.science/finding/{item.id}"
        assert item.pmcid is not None or item.doi_normalized is not None
    finally:
        conn.close()
