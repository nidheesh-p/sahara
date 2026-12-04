"""A deleted file is reported missing and removed from the index once."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from sahara.config import SaharaConfig
from sahara.library import IndexingService
from sahara.search.search_engine import IndexFileResult
from sahara.storage.state_db import StateDB


def _statuses(db: StateDB) -> dict[str, str]:
    return {r["relative_path"]: r["status"] for r in db.list_index_entries()}


def test_deleted_file_is_reported_and_cleaned_up_once(tmp_path: Path) -> None:
    content = tmp_path / "documents"
    content.mkdir()
    (content / "a.txt").write_text("alpha note", encoding="utf-8")
    (content / "b.txt").write_text("bravo note", encoding="utf-8")
    config = SaharaConfig(sync_folder=str(content), storage_mode="none")

    with StateDB(tmp_path / "state.db") as db:
        service = IndexingService(config, db)
        with patch.object(
            service._search,
            "index_file_with_result",
            return_value=IndexFileResult(indexed=True, reason="indexed"),
        ):
            first = service.index()
            assert first.indexed == 2

            (content / "b.txt").unlink()
            deleted = service.index()
            assert deleted.missing == 1
            assert _statuses(db)["b.txt"] == "missing"
            seen_at = {
                r["relative_path"]: r["last_seen_at"]
                for r in db.list_index_entries()
            }["b.txt"]

            for changed_only in (False, True):
                with patch.object(
                    db,
                    "delete_search_index_for_file",
                    wraps=db.delete_search_index_for_file,
                ) as cleanup:
                    again = service.index(changed_only=changed_only)
                assert again.missing == 0
                assert "missing" not in again.skipped_samples
                cleanup.assert_not_called()

            row = {r["relative_path"]: r for r in db.list_index_entries()}["b.txt"]
            assert row["status"] == "missing"
            assert row["last_seen_at"] == seen_at

            (content / "b.txt").write_text("bravo is back", encoding="utf-8")
            back = service.index()
            assert back.indexed == 2
            assert back.missing == 0
            assert _statuses(db)["b.txt"] == "indexed"

            (content / "b.txt").unlink()
            gone_again = service.index(changed_only=True)
            assert gone_again.missing == 1
            assert _statuses(db)["b.txt"] == "missing"
