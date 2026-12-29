from __future__ import annotations

import re
import tomllib
from pathlib import Path

from audit_science import cli

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_all_cli_error_codes_documented_in_readme() -> None:
    cli_source = (REPO_ROOT / "src" / "audit_science" / "cli.py").read_text(encoding="utf-8")
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    codes = sorted(set(re.findall(r'(?:_emit_error|_error_payload)\(\s*"([a-z_]+)"', cli_source)))
    assert len(codes) >= 15
    missing = [code for code in codes if f"`{code}`" not in readme_text]
    assert missing == [], f"Error codes missing from README.md: {missing}"


def test_sync_drop_guard_wording_matches_strict_gt_twenty_percent() -> None:
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "20% を超えて減少" in readme_text or "20% 超" in readme_text
    assert "20% 以上減少" not in readme_text

    parser = cli.build_parser()
    sync_help = ""
    for action in parser._actions:
        if isinstance(action.choices, dict) and "sync-index" in action.choices:
            sync_help = action.choices["sync-index"].format_help()
            break
    assert "more than 20 percent" in " ".join(sync_help.split())


def test_skill_md_covers_new_index_errors_and_untrusted_outputs() -> None:
    skill_text = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
    for token in (
        "schema_version_mismatch",
        "invalid_index",
        "untrusted_external_data",
        "check",
        "search",
    ):
        assert token in skill_text, f"Expected `{token}` in SKILL.md"


def test_runtime_dependencies_remain_zero() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["dependencies"] == []
