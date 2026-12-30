import json
import logging
import urllib3
from functools import reduce
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from pydantic import ValidationError
from tqdm import tqdm

from cropsprices.apiquery import query_paged_api
from cropsprices.models import Resource

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)


VALID_PREFIXES = [
    "ceny hurtowe i targowiskowe",
    "Rynek owoców i warzyw",
]

# New API (zsrir.minrol.gov.pl) constants
ZSRIR_REPORT_ID = 11
ZSRIR_FILE_LIST_URL = "https://zsrir.minrol.gov.pl/api/ZsrirData/GetReportFileList"
ZSRIR_DOWNLOAD_URL = "https://zsrir.minrol.gov.pl/api/ZsrirData/DownloadReportFile"

# Filename prefixes of fruit and vegetable bulletins. The report feed has also
# carried unrelated reports (e.g. pork), so anything else is skipped.
ZSRIR_FILENAME_PREFIXES = ("owoce i warzywa ", "ow_")


def is_produce_bulletin(filename: str) -> bool:
    """True if the file is a fruit and vegetable XLSX bulletin."""
    name = filename.lower()
    if not name.endswith(".xlsx"):
        return False
    if not name.startswith(ZSRIR_FILENAME_PREFIXES):
        logger.warning(f"Skipping unrecognised report file: {filename}")
        return False
    return True


class DownloadManager:
    def __init__(self, output_dir: str = "data/raw", overrides_dir: str = "data/overrides"):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.overrides_dir = Path(overrides_dir)
        self.overrides_dir.mkdir(parents=True, exist_ok=True)

    def extract_data(self, responses: List[Dict[str, Any]]):
        return reduce(
            lambda x, y: x + y, map(lambda page: page.get("data", []), responses), []
        )

    def filter_and_validate_resources(
        self, resources: List[Dict[str, Any]]
    ) -> List[Resource]:
        filtered_resources = []
        for resource in resources:
            title = resource.get("attributes", {}).get("title", "")
            if not any(title.startswith(p) for p in VALID_PREFIXES):
                continue
            try:
                r = Resource(**resource)
                filtered_resources.append(r)
            except ValidationError as e:
                logger.error(f"Validation error for resource: {e}")
        return filtered_resources

    def download_xlsx_files(self, resources: List[Resource]):
        xlsx_files = [
            (resource.id, file)
            for resource in resources
            for file in resource.attributes.files
            if file.format.lower() == "xlsx"
        ]

        manifest = []
        with tqdm(total=len(xlsx_files), desc="Downloading XLSX files") as pbar:
            for resource_id, file in xlsx_files:
                self._download_and_save(file, manifest, pbar, resource_id=resource_id)

        manifest_path = self.output_dir / "manifest.json"
        with open(manifest_path, "w") as f:
            json.dump(manifest, f, indent=2, default=str)
        logger.info(f"Saved manifest with {len(manifest)} files to {manifest_path}")

    def _download_and_save(self, file, manifest: list, pbar, resource_id: str | None = None):
        try:
            # Use provided resource_id (from API) or extract from URL (old API)
            if resource_id is None:
                file_id = str(file.download_url).split("/")[-2]
            else:
                file_id = resource_id
            filename = f"{file_id}.xlsx"
            filepath = self.output_dir / filename

            if filepath.exists():
                logger.info(f"Already exists: {filename}")
                manifest.append({"file_id": file_id, "filename": filename, "url": str(file.download_url)})
                pbar.update(1)
                return

            # Check for manual override before downloading
            override_path = self.overrides_dir / filename
            if override_path.exists():
                import shutil
                shutil.copy2(override_path, filepath)
                logger.info(f"Applied override: {filename}")
                manifest.append({"file_id": file_id, "filename": filename, "url": str(file.download_url), "source": "override"})
                pbar.update(1)
                return

            response = self._download_file(file.download_url)
            filepath.write_bytes(response.content)
            logger.info(f"Downloaded: {filename}")
            manifest.append({"file_id": file_id, "filename": filename, "url": str(file.download_url)})
        except Exception as e:
            logger.error(f"Error downloading {file.download_url}: {str(e)}")
        finally:
            pbar.update(1)

    def _download_file(self, url):
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        return response

    def process_resources(self, url: str, params: Dict[str, str]):
        all_responses = query_paged_api(url, params)
        all_resources = self.extract_data(all_responses)
        filtered_resources = self.filter_and_validate_resources(all_resources)

        logger.info(f"Validated {len(filtered_resources)} resources")
        self.download_xlsx_files(filtered_resources)

    def process_new_api(self, report_id: int = ZSRIR_REPORT_ID):
        """Download all XLSX files from the new zsrir.minrol.gov.pl API.

        Transforms the new API response into Resource objects and reuses
        the existing download infrastructure (overrides, dedup, manifest).
        """
        resp = requests.get(
            ZSRIR_FILE_LIST_URL,
            params={"id": report_id},
            timeout=30,
            headers={"Accept": "application/json"},
            verify=False,
        )
        resp.raise_for_status()
        files = resp.json().get("reportFiles", [])

        resources = []
        for f in files:
            filename = f.get("filename", "")
            if not is_produce_bulletin(filename):
                continue
            resource = Resource(
                id=str(f["id"]),
                attributes={
                    "title": filename,
                    "modified": f.get("publishedDateTime", ""),
                    "files": [{
                        "format": "xlsx",
                        "download_url": f"{ZSRIR_DOWNLOAD_URL}?id={f['id']}",
                    }],
                },
            )
            resources.append(resource)

        logger.info(f"New API: found {len(resources)} XLSX files")
        self.download_xlsx_files(resources)
