"""Tests for source-only ingestion safeguards that do not call external APIs."""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import src.ingestion as ingestion
from src.ingestion import SourceDataUnavailable, _study_geometries, _utc_now


class TestSourceOnlyIngestion(unittest.TestCase):
    def setUp(self):
        with open(ROOT / "config" / "dc_clusters.json", "r", encoding="utf-8") as file_handle:
            self.config = json.load(file_handle)
        self.original_gee_state = ingestion._GEE_INITIALIZED

    def tearDown(self):
        ingestion._GEE_INITIALIZED = self.original_gee_state

    def test_study_site_schema_has_no_estimated_operational_fields(self):
        clusters = self.config.get("clusters", [])
        self.assertGreaterEqual(len(clusters), 5)
        unsupported_fields = {"capacity_mw_est", "cooling_type", "operational_year", "facility_type"}
        for cluster in clusters:
            self.assertTrue(8.0 <= cluster["latitude"] <= 36.0)
            self.assertTrue(68.0 <= cluster["longitude"] <= 97.0)
            self.assertFalse(unsupported_fields.intersection(cluster))

    def test_extractors_fail_closed_without_authenticated_source_access(self):
        ingestion._GEE_INITIALIZED = False
        with self.assertRaises(SourceDataUnavailable):
            ingestion.extract_landsat_lst(19.1412, 73.0089, "2023-01-01", "2023-12-31")
        with self.assertRaises(SourceDataUnavailable):
            ingestion.extract_sentinel_indices(19.1412, 73.0089, "2023-01-01", "2023-12-31")
        with self.assertRaises(SourceDataUnavailable):
            ingestion.extract_era5_climate(19.1412, 73.0089, "2023-01-01", "2023-12-31")

    def test_study_geometry_requires_authenticated_source_access(self):
        ingestion._GEE_INITIALIZED = False
        with self.assertRaises(SourceDataUnavailable):
            _study_geometries(19.1412, 73.0089, 500, 1500, 4000)

    def test_retrieval_timestamp_is_utc(self):
        self.assertTrue(_utc_now().endswith("Z"))


if __name__ == "__main__":
    unittest.main()
