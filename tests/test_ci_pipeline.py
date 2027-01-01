"""Tests for the CI pipeline: bulletin filtering and year rollover."""

import json
from datetime import date

import pandas as pd
import pyarrow.ipc as ipc
import pytest

from cropsprices import ci_pipeline
from cropsprices.arrow_db import update_database, write_archive_files


def _file(file_id: int, filename: str) -> dict:
    return {"id": file_id, "filename": filename, "publishedDateTime": "2026-12-29T14:36:44"}


def _rows(day: str, price: float = 2.0, product: str = "Jabłka", unit: str = "kg") -> pd.DataFrame:
    return pd.DataFrame([{
        "Date": pd.Timestamp(day),
        "Product": product,
        "Place": "Bronisze",
        "Origin": "KRAJOWE",
        "Unit": unit,
        "category": "owoce",
        "price_min": price,
        "price_max": price + 1,
    }])


def _stored(root, subdir: str) -> pd.DataFrame:
    """Rows of one year/archive directory, sorted by date."""
    frames = [ipc.open_file(f).read_all().to_pandas() for f in (root / subdir).glob("*.arrow")]
    return pd.concat(frames).sort_values(["date", "unit"]).reset_index(drop=True)


def _dirs(root) -> list[str]:
    return sorted(d.name for d in root.iterdir() if d.is_dir())


def _manifest(root) -> dict:
    return json.loads((root / "manifest.json").read_text())


@pytest.fixture
def db(tmp_path):
    """A database with 2025 in the archive and 2026 as the current year."""
    update_database(
        pd.concat([_rows("2025-06-04", 1.0), _rows("2026-12-16", 2.0)]),
        tmp_path,
        today=date(2026, 12, 20),
    )
    return tmp_path


class TestBulletinFilter:
    def test_ignores_unrelated_reports_even_when_newest(self, monkeypatch):
        monkeypatch.setattr(ci_pipeline, "_fetch_report_files", lambda: [
            _file(5448, "owoce i warzywa 50_2026.xlsx"),
            _file(5471, "wieprzowina 51_2026.xlsx"),
            _file(5476, "wieprzowina 51_2026.pdf"),
            _file(4315, "ow_wa 31_2026.xlsx"),
            _file(5449, "owoce i warzywa 50_2026.pdf"),
        ])

        assert [b["id"] for b in ci_pipeline.fetch_latest_bulletins()] == ["5448", "4315"]


    def test_ignores_skipped_bulletins(self, monkeypatch):
        monkeypatch.setattr(ci_pipeline, "_fetch_report_files", lambda: [
            _file(5448, "owoce i warzywa 50_2026.xlsx"),
            _file(5484, "owoce i warzywa 51_2026.xlsx"),
        ])

        assert [b["id"] for b in ci_pipeline.fetch_latest_bulletins()] == ["5448"]


class TestYearRollover:
    def test_first_rows_of_a_new_year_roll_the_database(self, db):
        year = update_database(_rows("2027-01-06", 3.0), db, today=date(2027, 1, 14))

        assert year == 2027
        assert _dirs(db) == ["2027", "archive-2026"]
        assert [d.year for d in _stored(db, "archive-2026")["date"]] == [2025, 2026]
        assert [d.year for d in _stored(db, "2027")["date"]] == [2027]
        manifest = _manifest(db)
        assert manifest["currentYear"] == 2027
        assert manifest["archiveYear"] == 2026
        assert manifest["years"] == [2025, 2026, 2027]

    def test_one_bulletin_spanning_two_years(self, db):
        update_database(
            pd.concat([_rows("2026-12-30", 2.5), _rows("2027-01-02", 3.0)]),
            db, today=date(2027, 1, 14),
        )

        assert len(_stored(db, "archive-2026")) == 3
        assert len(_stored(db, "2027")) == 1

    def test_late_bulletin_after_rollover_goes_to_archive(self, db):
        update_database(_rows("2027-01-06", 3.0), db, today=date(2027, 1, 14))
        version = _manifest(db)["archiveVersion"]

        update_database(_rows("2026-12-23", 2.5), db, today=date(2027, 1, 21))

        assert _dirs(db) == ["2027", "archive-2026"]
        assert len(_stored(db, "archive-2026")) == 3
        assert len(_stored(db, "2027")) == 1
        assert _manifest(db)["archiveVersion"] != version

    def test_weekly_update_leaves_archive_untouched(self, db):
        archive_file = next((db / "archive-2025").glob("*.arrow"))
        before = archive_file.stat().st_mtime_ns

        update_database(_rows("2026-12-23", 2.5), db, today=date(2026, 12, 30))

        assert archive_file.stat().st_mtime_ns == before
        assert len(_stored(db, "2026")) == 2

    def test_future_date_is_rejected_without_writing(self, db):
        before = _manifest(db)

        with pytest.raises(ValueError, match="future"):
            update_database(_rows("2027-01-06"), db, today=date(2026, 12, 30))

        assert _dirs(db) == ["2026", "archive-2025"]
        assert _manifest(db) == before


class TestMerge:
    def test_correction_replaces_the_existing_row(self, db):
        update_database(_rows("2026-12-16", 9.0), db, today=date(2026, 12, 30))

        assert _stored(db, "2026")["price_min"].tolist() == [9.0]

    def test_same_product_in_two_units_is_kept(self, db):
        update_database(_rows("2026-12-16", 4.0, unit="szt."), db, today=date(2026, 12, 30))

        assert sorted(f.name for f in (db / "2026").glob("*.arrow")) == [
            "Jabłka-kg-KRAJOWE.arrow", "Jabłka-szt.-KRAJOWE.arrow",
        ]

    def test_rollover_keeps_existing_rows_that_share_a_key(self, tmp_path):
        """Historical data holds several quotes per key; a roll must not drop them."""
        history = pd.concat([_rows("2025-06-04", 1.0), _rows("2025-06-04", 1.5)])
        history["year"] = 2025
        write_archive_files(history, tmp_path, 2026)

        update_database(_rows("2026-01-07"), tmp_path, today=date(2026, 1, 14))

        assert len(_stored(tmp_path, "archive-2025")) == 2
