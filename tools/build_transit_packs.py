#!/usr/bin/env python3
"""Build the transit packs one source at a time, so that a failing source leaves its previous pack in place.

The ``transit-packs`` job of ``.github/workflows/gtfs-assets-ci.yml`` downloads the regional railways and city
networks with ``tools/acquire_transit_sources.py --keep-going`` (a source that cannot be downloaded or converted is
recorded under ``failed`` in ``acquisition.json`` and left out) and then runs this tool:

1. every asset directory named by ``<out>/manifests/<directory>.json`` starts in ``<out>/publish/<directory>`` as the
   published copy in the checkout (``app/src/main/assets/gtfs-transit``, ``app/src/personal/assets/gtfs-personal``);
2. each acquired source of that directory is built alone on it (``build_gtfs_packs.build_packs`` with ``only``: the
   other packs keep their bytes and manifest entries); a source whose build fails is recorded under ``failed`` and
   its previous pack stays, so one source never stops the others (until December 2026 one failing feed, Milano ATM
   past the per-table limit, Genova's 503 or Mi.Co.Tra.'s trips without stop times, stopped every city pack);
3. ``<out>/publish/acquisition.json`` gets the report with ``built`` and ``failed``.

``--failures <acquisition.json>`` then lists the failed sources and exits 1 when there is one: the workflow runs it
after the print step, so the packs that did build reach ``tools/apply_ci_gtfs_refresh.py`` (a pack missing from the
print, or printed unchanged, stays as it is) and the job still shows the failures.  Downloaded text reaches the log
in the error messages: the steps that run this tool stop workflow commands (audit A7-02).

    python3 -I tools/build_transit_packs.py --out "$RUNNER_TEMP/transit" --generated-at 2026-12-28
    python3 -I tools/build_transit_packs.py --failures "$RUNNER_TEMP/transit/publish/acquisition.json"
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import build_gtfs_packs as builder  # noqa: E402
from acquire_transit_sources import log_safe  # noqa: E402

# The published copy each asset directory starts from (the checkout of the dispatched commit).
PUBLISHED_DIRECTORIES: Mapping[str, Path] = {
    "gtfs-transit": ROOT / "app/src/main/assets/gtfs-transit",
    "gtfs-personal": ROOT / "app/src/personal/assets/gtfs-personal",
}


def _seed(target: Path, published: Path | None) -> None:
    target.mkdir(parents=True, exist_ok=True)
    if published is not None and published.is_dir():
        for item in published.iterdir():
            if item.is_file():
                shutil.copyfile(item, target / item.name)


def build_directories(
    out: Path,
    generated_at: str,
    *,
    published: Mapping[str, Path] = PUBLISHED_DIRECTORIES,
    build: Callable[..., Any] = builder.build_packs,
) -> dict[str, Any]:
    """Build every acquired source of every manifest of ``out`` alone on the published copy of its directory; the
    report of ``out/acquisition.json`` with ``built`` and ``failed`` (source -> reason), also written to
    ``out/publish/acquisition.json``."""
    report: dict[str, Any] = json.loads((out / "acquisition.json").read_text(encoding="utf-8"))
    failed: dict[str, str] = dict(report.get("failed") or {})
    acquired = set((report.get("packs") or {}).keys())
    built: list[str] = []
    publish = out / "publish"
    for manifest_path in sorted((out / "manifests").glob("*.json")):
        directory = manifest_path.stem
        target = publish / directory
        _seed(target, published.get(directory))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for entry in manifest["packs"]:
            source_id = str(entry["sourceId"])
            if source_id in failed or source_id not in acquired:
                continue
            # The packs already in the directory keep their entries; a source not yet published in it (new, or never
            # built) is left out of this build unless it is the one built now.
            current = target / "manifest.json"
            published_ids = (
                {str(pack["sourceId"]) for pack in json.loads(current.read_text(encoding="utf-8"))["packs"]}
                if current.is_file() else set()
            )
            packs = [pack for pack in manifest["packs"] if pack["sourceId"] == source_id or pack["sourceId"] in published_ids]
            with tempfile.TemporaryDirectory(prefix="transit-manifest-") as temporary:
                one = Path(temporary) / f"{directory}.json"
                one.write_text(json.dumps({**manifest, "packs": packs}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                try:
                    build(out / "input", target, manifest_path=one, generated_at=generated_at,
                          only=[source_id] if published_ids else None)
                except Exception as error:  # noqa: BLE001 - any failure of one source keeps its previous pack
                    failed[source_id] = f"{type(error).__name__}: {error}"
                    print(f"  {source_id}: NON aggiornato ({log_safe(failed[source_id])}); resta il pack precedente", flush=True)
                    continue
            built.append(source_id)
            print(f"  {source_id}: costruito", flush=True)
    report["built"] = built
    report["failed"] = failed
    publish.mkdir(parents=True, exist_ok=True)
    (publish / "acquisition.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


def failures(report_path: Path) -> list[str]:
    """The failed sources of a report, one line each."""
    report = json.loads(report_path.read_text(encoding="utf-8"))
    return [f"{source_id}: {reason}" for source_id, reason in sorted((report.get("failed") or {}).items())]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, help="la directory di tools/acquire_transit_sources.py --out")
    parser.add_argument("--generated-at")
    parser.add_argument("--failures", type=Path, metavar="ACQUISITION_JSON", help="elenca le fonti non aggiornate; esce con 1 se ce n'è una")
    args = parser.parse_args(argv)
    if args.failures is not None:
        lines = failures(args.failures)
        for line in lines:
            print("NON aggiornato: " + log_safe(line), file=sys.stderr)
        if lines:
            print(f"Fonti dei pack di trasporto non aggiornate (pack precedenti mantenuti): {len(lines)}", file=sys.stderr)
        return 1 if lines else 0
    if args.out is None or args.generated_at is None:
        parser.error("--out e --generated-at sono obbligatori")
    report = build_directories(args.out, args.generated_at)
    print(json.dumps({"built": report["built"], "failed": sorted(report["failed"])}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
