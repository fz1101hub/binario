"""tools/build_transit_packs.py and acquire_transit_sources --keep-going: one failing transit source keeps its previous
pack and never stops the others."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import acquire_transit_sources as acquire  # noqa: E402
import build_transit_packs as transit  # noqa: E402


def manifest(*source_ids: str) -> dict:
    return {"schemaVersion": 4, "generatedAt": "2026-12-28", "purpose": "test",
            "packs": [{"sourceId": source_id, "asset": f"gtfs-transit/{source_id}.zip"} for source_id in source_ids]}


class BuildDirectoriesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="transit-build-test-"))
        self.out = self.temp / "out"
        (self.out / "manifests").mkdir(parents=True)
        (self.out / "input").mkdir()
        # a, b, c downloaded; d did not (Genova's 503); c is new, not yet published.
        (self.out / "acquisition.json").write_text(json.dumps(
            {"packs": {"a": {}, "b": {}, "c": {}}, "failed": {"d": "AcquisitionError: HTTP Error 503"}}), encoding="utf-8")
        (self.out / "manifests" / "gtfs-transit.json").write_text(json.dumps(manifest("a", "b", "c", "d")), encoding="utf-8")
        self.published = self.temp / "published"
        self.published.mkdir()
        (self.published / "manifest.json").write_text(json.dumps(manifest("a", "b", "d")), encoding="utf-8")
        for source_id in ("a", "b", "d"):
            (self.published / f"{source_id}.zip").write_bytes(f"old {source_id}".encode())

    def test_a_failing_build_keeps_its_previous_pack_and_the_others_build(self) -> None:
        calls: list[tuple[list[str], list[str] | None]] = []

        def build(input_dir: Path, output_dir: Path, *, manifest_path: Path, generated_at: str, only: list[str] | None) -> None:
            listed = [pack["sourceId"] for pack in json.loads(manifest_path.read_text(encoding="utf-8"))["packs"]]
            calls.append((listed, only))
            if only == ["b"]:
                raise RuntimeError("b: i trip filtrati non hanno stop_times")
            (output_dir / f"{only[0]}.zip").write_bytes(f"new {only[0]}".encode())
            current = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
            ids = [pack["sourceId"] for pack in current["packs"]]
            if only[0] not in ids:
                current["packs"].append({"sourceId": only[0], "asset": f"gtfs-transit/{only[0]}.zip"})
            (output_dir / "manifest.json").write_text(json.dumps(current), encoding="utf-8")

        report = transit.build_directories(self.out, "2026-12-28", published={"gtfs-transit": self.published}, build=build)
        # Each acquired source alone, on the published copy: the packs already published are listed, a new one only
        # when it is the one built; the source that did not download is never built.
        self.assertEqual([(["a", "b", "d"], ["a"]), (["a", "b", "d"], ["b"]), (["a", "b", "c", "d"], ["c"])], calls)
        self.assertEqual(["a", "c"], report["built"])
        self.assertEqual({"b", "d"}, set(report["failed"]))
        self.assertIn("stop_times", report["failed"]["b"])
        target = self.out / "publish" / "gtfs-transit"
        self.assertEqual(b"new a", (target / "a.zip").read_bytes())
        self.assertEqual(b"old b", (target / "b.zip").read_bytes())
        self.assertEqual(b"old d", (target / "d.zip").read_bytes())
        self.assertEqual(b"new c", (target / "c.zip").read_bytes())
        written = json.loads((self.out / "publish" / "acquisition.json").read_text(encoding="utf-8"))
        self.assertEqual(report, written)
        with mock.patch("sys.stderr"):
            self.assertEqual(1, transit.main(["--failures", str(self.out / "publish" / "acquisition.json")]))
        self.assertEqual(["b: RuntimeError: b: i trip filtrati non hanno stop_times", "d: AcquisitionError: HTTP Error 503"],
                         transit.failures(self.out / "publish" / "acquisition.json"))

    def test_without_a_published_directory_the_first_source_builds_alone(self) -> None:
        calls: list[list[str] | None] = []

        def build(input_dir: Path, output_dir: Path, *, manifest_path: Path, generated_at: str, only: list[str] | None) -> None:
            calls.append(only)
            listed = json.loads(manifest_path.read_text(encoding="utf-8"))["packs"]
            (output_dir / "manifest.json").write_text(json.dumps({"packs": listed}), encoding="utf-8")

        report = transit.build_directories(self.out, "2026-12-28", published={}, build=build)
        self.assertEqual([None, ["b"], ["c"]], calls)
        self.assertEqual(["a", "b", "c"], report["built"])

    def test_no_failure_exits_zero(self) -> None:
        path = self.temp / "acquisition.json"
        path.write_text(json.dumps({"packs": {"a": {}}, "failed": {}, "built": ["a"]}), encoding="utf-8")
        self.assertEqual(0, transit.main(["--failures", str(path)]))


class KeepGoingAcquisitionTest(unittest.TestCase):
    def test_a_failing_download_is_recorded_and_skipped_only_with_keep_going(self) -> None:
        out = Path(tempfile.mkdtemp(prefix="transit-acquire-test-"))
        packs = [{"sourceId": "genova", "sourceUrl": "https://example.test/genova.zip", "format": "gtfs"},
                 {"sourceId": "firenze", "sourceUrl": "https://example.test/firenze.zip", "format": "gtfs"}]

        def download(url: str, target: Path, allow_http: bool = False) -> dict:
            if "genova" in url:
                raise acquire.AcquisitionError("download fallito https://example.test/genova.zip: HTTP Error 503")
            import zipfile
            target.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(target, "w") as archive:
                archive.writestr("agency.txt", "agency_id\nA\n")
            return {"sha256": "x", "bytes": 1, "finalUrl": url}

        with mock.patch.object(acquire, "download", side_effect=download), mock.patch("builtins.print"):
            report = acquire.acquire(packs, out, keep_going=True)
            self.assertEqual(["firenze"], sorted(report["packs"]))
            self.assertIn("503", report["failed"]["genova"])
            self.assertTrue((out / "input" / "firenze.zip").is_file())
            with self.assertRaises(acquire.AcquisitionError):
                acquire.acquire(packs, out / "again")


if __name__ == "__main__":
    unittest.main()
