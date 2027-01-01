"""Production CI pipeline: check API → download new XLSX → merge with Arrow → write.

Self-contained script for GitHub Actions. No intermediate files committed to repo.
Uses a temp directory for XLSX processing and a marker file for state tracking.
"""

import io
import json
import logging
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from cropsprices.apiquery import PagedAPIQuery
from cropsprices.arrow_db import (
    normalize_dataframe,
    pivot_min_max,
    update_database,
)
from cropsprices.download_manager import is_produce_bulletin
from cropsprices.models import Resource
from cropsprices.parsers import parse_excel
from cropsprices.product_normalize import normalize_product

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

API_URL = (
    "https://api.dane.gov.pl/1.4/datasets/912,"
    "zintegrowany-system-rolniczej-informacji-rynkowej-"
    "biuletyny-informacyjne-rynek-owocow-i-warzyw-swieych/resources"
)
PUBLIC_DATA_DIR = Path("public/data")
MARKER_PATH = Path("data/.last-bulletin-id")
OVERRIDES_DIR = Path("data/overrides")

VEG_SHEET_NAMES = ["ceny hurt_warz", "HURT WARZ", "WK"]
FRUIT_SHEET_NAMES = ["ceny hurt_owoc", "HURT OWOC", "OK"]


def read_marker() -> dict | None:
    if MARKER_PATH.exists():
        return json.loads(MARKER_PATH.read_text())
    return None


def write_marker(resource_id: str, title: str, modified: str) -> None:
    """Write marker file to track the last processed bulletin.

    ``resource_id`` is stored as-is and compared on the next run to decide
    whether new data is available.
    """
    MARKER_PATH.parent.mkdir(parents=True, exist_ok=True)
    MARKER_PATH.write_text(json.dumps({
        "id": resource_id,
        "title": title,
        "modified": modified,
    }, indent=2, ensure_ascii=False))


REPORT_FILE_LIST_URL = "https://zsrir.minrol.gov.pl/api/ZsrirData/GetReportFileList"
REPORT_DOWNLOAD_URL = "https://zsrir.minrol.gov.pl/api/ZsrirData/DownloadReportFile"
# Report ID 11 (fruit) and 12 (vegetable) share identical XLSX files.
ZSRIR_REPORT_ID = 11
# Published without usable data, so never processed.
SKIPPED_BULLETIN_IDS = {
    5484,  # 51_2026: abridged edition with no wholesale prices
}


def _retry_session() -> requests.Session:
    """Create a requests.Session with automatic retries on transient errors."""
    session = requests.Session()
    retries = Retry(total=3, backoff_factor=2,
                    status_forcelist=[502, 503, 504])
    adapter = HTTPAdapter(max_retries=retries)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _fetch_report_files() -> list[dict]:
    """Fetch the raw file list from zsrir.minrol.gov.pl."""
    session = _retry_session()
    resp = session.get(REPORT_FILE_LIST_URL, params={"id": ZSRIR_REPORT_ID},
                       timeout=60, headers={"Accept": "application/json"},
                       verify=False)
    resp.raise_for_status()
    return resp.json().get("reportFiles", [])


def _bulletin_from_file(file_info: dict) -> dict:
    """Transform a single API file entry into the dict shape main() expects.

    Uses the API's unique ``id`` (sequential, monotonically increasing)
    rather than the bulletin week number extracted from the filename,
    because week numbers repeat every year.
    """
    return {
        "id": str(file_info["id"]),
        "attributes": {
            "title": file_info["filename"],
            "modified": file_info["publishedDateTime"],
            "dateFrom": file_info.get("dateFrom", ""),
            "dateTo": file_info.get("dateTo", ""),
            "files": [{
                "format": "xlsx",
                "download_url": f"{REPORT_DOWNLOAD_URL}?id={file_info['id']}",
            }],
        },
    }


def fetch_latest_bulletins() -> list[dict]:
    """Fetch the most recent bulletin resources from zsrir.minrol.gov.pl."""
    files = _fetch_report_files()
    bulletins = [
        _bulletin_from_file(f) for f in files
        if is_produce_bulletin(f.get("filename", ""))
        and f["id"] not in SKIPPED_BULLETIN_IDS
    ]
    bulletins.sort(key=lambda b: int(b["id"]), reverse=True)
    return bulletins


def download_xlsx(url: str, dest: Path) -> bool:
    """Download a single XLSX file. Returns True on success."""
    try:
        session = _retry_session()
        resp = session.get(url, timeout=90, verify=False)
        resp.raise_for_status()
        dest.write_bytes(resp.content)
        return True
    except Exception as e:
        logger.error(f"Download failed {url}: {e}")
        return False


def parse_xlsx_file(filepath: Path) -> pd.DataFrame | None:
    """Parse one XLSX file into a normalized, pivoted DataFrame."""
    raw = filepath.read_bytes()
    frames = []

    for sheet_names, is_fruit in [(VEG_SHEET_NAMES, False), (FRUIT_SHEET_NAMES, True)]:
        for skiprows in range(5):
            for name in sheet_names:
                try:
                    rows = parse_excel(io.BytesIO(raw), sheet_name=name,
                                       is_fruit=is_fruit, skiprows=skiprows)
                    if rows:
                        df = pd.DataFrame(rows)
                        df["category"] = "owoce" if is_fruit else "warzywa"
                        frames.append(df)
                        break
                except Exception:
                    continue
            else:
                continue
            break

    if not frames:
        return None

    combined = pd.concat(frames, ignore_index=True)
    combined = normalize_dataframe(combined)
    combined = pivot_min_max(combined)
    combined["Date"] = pd.to_datetime(combined["Date"])
    return combined


def main() -> None:
    logger.info("CI pipeline: checking for new bulletins")

    # 1. Query API
    bulletins = fetch_latest_bulletins()
    if not bulletins:
        logger.info("No relevant bulletins found in API response")
        sys.exit(0)

    latest = bulletins[0]
    latest_id = latest["id"]
    latest_title = latest["attributes"]["title"]
    latest_modified = latest["attributes"]["modified"]

    # 2. Check marker
    marker = read_marker()
    if marker and marker.get("id") == str(latest_id):
        logger.info(f"No new data (latest: {latest_title})")
        sys.exit(0)

    logger.info(f"New bulletin: {latest_title} (id={latest_id})")

    # 3. Download all new bulletins to temp dir
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        new_count = 0

        for res in bulletins:
            res_id = res["id"]
            # Skip if already processed (marker covers the latest; also check older).
            # Old markers use dane.gov.pl resource IDs (hundreds of thousands);
            # new markers use zsrir.minrol.gov.pl API file IDs (low thousands).
            # On first run the old id is larger than any new API id so nothing
            # would match — detect this by checking whether the marker id looks
            # like the old format.
            marker_id = int(marker.get("id", 0)) if marker else 0
            if marker and marker_id < 100_000 and int(res_id) <= marker_id:
                continue

            xlsx_files = [
                f for f in res["attributes"]["files"]
                if f["format"].lower() == "xlsx"
            ]
            for f in xlsx_files:
                dest = tmp / f"{res_id}.xlsx"
                override = OVERRIDES_DIR / f"{res_id}.xlsx"
                if override.exists():
                    import shutil
                    shutil.copy2(override, dest)
                    logger.info(f"Applied override for bulletin {res_id}")
                    new_count += 1
                elif download_xlsx(str(f["download_url"]), dest):
                    new_count += 1

        if new_count == 0:
            logger.info("No new XLSX files downloaded")
            sys.exit(0)

        logger.info(f"Downloaded {new_count} new XLSX files")

        # 4. Parse all new XLSX files
        new_dfs = []
        for xlsx in sorted(tmp.glob("*.xlsx")):
            df = parse_xlsx_file(xlsx)
            if df is not None and not df.empty:
                new_dfs.append(df)
                logger.info(f"Parsed {xlsx.name}: {len(df)} rows")
            else:
                logger.warning(f"Failed to parse {xlsx.name}")

        if not new_dfs:
            logger.error("No data parsed from new files")
            sys.exit(1)

        # 5. Merge into the Arrow database (rolls over to a new year if needed)
        new_df = pd.concat(new_dfs, ignore_index=True)
        current_year = update_database(new_df, PUBLIC_DATA_DIR)

    # 6. Update marker
    write_marker(latest_id, latest_title, latest_modified)
    logger.info(f"Done: merged {len(new_dfs)} datasets for {current_year}")


if __name__ == "__main__":
    main()
