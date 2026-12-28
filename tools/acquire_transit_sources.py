#!/usr/bin/env python3
"""Acquire the regional-railway and city-network timetables registered in ``tools/transit_packs.json``.

Run on a CI runner (``gtfs-assets-ci.yml``, input ``transit_packs``) with ``python3 -I`` from the repository root:
the development container cannot reach the publishers.  For every selected pack the tool downloads the registered
archive once (packs sharing a source share the download), converts NeTEx from the Italian National Access Point with
``tools/netex_to_gtfs.py``, and writes

* ``OUT/input/<asset file>``: the complete GTFS archive that ``tools/build_gtfs_packs.py`` filters;
* ``OUT/manifests/<directory>.json``: the source manifest of each asset directory (``gtfs-transit`` for every build,
  ``gtfs-personal`` for personal builds), in the format of ``app/src/main/assets/gtfs/manifest.json``;
* ``OUT/acquisition.json``: what was downloaded (URL, final URL, bytes, SHA-256, conversion counts).

Everything downloaded is untrusted data: it is parsed only by this repository's standard-library code and never
executed.  Downloads are HTTPS only, except a source registered with ``"transport": "http"``: its bytes must then
equal those of the HTTPS mirror named in ``corroborateWith`` (the same file, fetched over an authenticated channel),
or, without a mirror, the pack must be a personal-build pack whose registry entry says why no HTTPS copy exists.

A source registered with ``"candidate": true`` is not yet in the app: ``build=all`` (the weekly refresh) leaves it out
and only a dispatch naming it (``build=<sourceId>``) acquires and builds it, for review.  ``tools/apply_ci_gtfs_refresh.py
--add-new <sourceId>`` then adds the printed pack to its directory and to ``TransitGtfsPacks.kt`` from the entry's
``android`` block, after which the flag is removed.  A publisher that versions its download URL (``version=YYYYMMDD``)
names a reviewed ``latestVersion`` page and pattern: the acquisition reads the page and takes the highest version it
lists, never another host or path, and falls back to the registered URL when the page cannot be read.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import ci_log_frames  # noqa: E402
import netex_to_gtfs  # noqa: E402

REGISTRY = ROOT / "tools" / "transit_packs.json"
MAX_DOWNLOAD_BYTES = 400 * 1024 * 1024
USER_AGENT = "Binario-GTFS-build/0.20.4 (release tooling; read-only)"
DIRECTORIES = {"gtfs-transit", "gtfs-personal"}
FORMATS = {"gtfs", "netex"}
KINDS = {"rail", "urban"}
RETRYABLE_STATUS = {500, 502, 503, 504}
RETRY_DELAY_SECONDS = 20
# The publisher page read for the latest version of a versioned download (``latestVersion``).
MAX_VERSION_PAGE_BYTES = 4 * 1024 * 1024
ANDROID_KINDS = {"rail": "RAIL", "urban": "URBAN"}


def log_safe(value: object) -> str:
    """``value`` on one log line with control characters escaped (same rule as ``build_gtfs_packs.log_safe``)."""
    return "".join(
        character if character.isprintable() or character == " " else character.encode("unicode_escape").decode("ascii")
        for character in str(value)
    )


class AcquisitionError(RuntimeError):
    """A registered source could not be acquired completely and safely."""


def load_registry(path: Path = REGISTRY) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schemaVersion") != 1 or not isinstance(payload.get("packs"), list):
        raise AcquisitionError("registro transit_packs.json non valido")
    seen: set[str] = set()
    for pack in payload["packs"]:
        source_id = pack.get("sourceId")
        if not isinstance(source_id, str) or not source_id or source_id in seen:
            raise AcquisitionError(f"sourceId mancante o duplicato: {source_id!r}")
        seen.add(source_id)
        if pack.get("directory") not in DIRECTORIES or pack.get("format") not in FORMATS or pack.get("kind") not in KINDS:
            raise AcquisitionError(f"{source_id}: directory, formato o tipo non validi")
        personal = pack.get("directory") == "gtfs-personal"
        if (pack.get("distribution") == "personal") != personal:
            raise AcquisitionError(f"{source_id}: distribution e directory incoerenti")
        url = pack.get("sourceUrl")
        if not isinstance(url, str):
            raise AcquisitionError(f"{source_id}: sourceUrl mancante")
        scheme = urllib.parse.urlparse(url).scheme
        transport = pack.get("transport", "https")
        if scheme != transport or transport not in {"https", "http"}:
            raise AcquisitionError(f"{source_id}: sourceUrl {url} non usa il trasporto dichiarato {transport}")
        if transport == "http":
            mirror = pack.get("corroborateWith")
            if mirror is None and not (personal and pack.get("httpReason")):
                raise AcquisitionError(f"{source_id}: HTTP richiede un mirror HTTPS o un pack personale con httpReason")
            if mirror is not None and urllib.parse.urlparse(mirror).scheme != "https":
                raise AcquisitionError(f"{source_id}: corroborateWith deve essere HTTPS")
        for field in ("licence", "attribution", "notes"):
            if not isinstance(pack.get(field), str) or not pack[field].strip():
                raise AcquisitionError(f"{source_id}: {field} mancante")
        if not isinstance(pack.get("candidate", False), bool):
            raise AcquisitionError(f"{source_id}: candidate deve essere true o false")
        if pack.get("candidate"):
            # A candidate is added to the app by apply_ci_gtfs_refresh.py --add-new, from this block.
            android_registration(pack)
        if "latestVersion" in pack:
            version_rule(pack)
    return payload["packs"]


def android_registration(pack: dict[str, Any]) -> dict[str, Any]:
    """The ``android`` block of a registry entry: what ``TransitGtfsPacks.kt`` needs beyond the manifest (the city
    areas of an urban pack, the operator suffixes of catalogue station names).  Kind and personal-only follow ``kind``
    and ``directory``."""
    source_id = pack["sourceId"]
    block = pack.get("android")
    if not isinstance(block, dict) or set(block) - {"areas", "catalogueNameSuffixes"}:
        raise AcquisitionError(f"{source_id}: blocco android mancante o con campi sconosciuti")
    areas = block.get("areas", [])
    if not isinstance(areas, list) or (pack["kind"] == "urban" and not areas):
        raise AcquisitionError(f"{source_id}: un pack urbano ha bisogno di almeno un'area")
    for area in areas:
        if not isinstance(area, dict) or set(area) != {"name", "latitude", "longitude", "radiusKm"}:
            raise AcquisitionError(f"{source_id}: area non valida {area!r}")
        numbers = (area["latitude"], area["longitude"], area["radiusKm"])
        if not isinstance(area["name"], str) or not area["name"].strip() or '"' in area["name"] or "\\" in area["name"] \
                or not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in numbers) \
                or not (-90 <= area["latitude"] <= 90 and -180 <= area["longitude"] <= 180 and 0 < area["radiusKm"] <= 50):
            raise AcquisitionError(f"{source_id}: area non valida {area!r}")
    suffixes = block.get("catalogueNameSuffixes", [])
    if not isinstance(suffixes, list) or not all(isinstance(item, str) and item.strip() and '"' not in item and "\\" not in item for item in suffixes):
        raise AcquisitionError(f"{source_id}: catalogueNameSuffixes non valido")
    return {"kind": ANDROID_KINDS[pack["kind"]], "areas": areas, "catalogueNameSuffixes": suffixes,
            "personalOnly": pack["directory"] == "gtfs-personal"}


def version_rule(pack: dict[str, Any]) -> tuple[str, re.Pattern[str]]:
    """The reviewed ``latestVersion`` rule: an HTTPS page on the host of ``sourceUrl`` and a pattern whose one group
    is the version digits, matching ``sourceUrl`` itself (so only those digits can change)."""
    source_id = pack["sourceId"]
    rule = pack.get("latestVersion")
    if not isinstance(rule, dict) or set(rule) != {"page", "pattern"}:
        raise AcquisitionError(f"{source_id}: latestVersion vuole page e pattern")
    page = urllib.parse.urlparse(str(rule["page"]))
    if page.scheme != "https" or page.hostname != urllib.parse.urlparse(pack["sourceUrl"]).hostname:
        raise AcquisitionError(f"{source_id}: la pagina delle versioni deve essere HTTPS sullo stesso host del download")
    try:
        pattern = re.compile(str(rule["pattern"]))
    except re.error as error:
        raise AcquisitionError(f"{source_id}: pattern latestVersion non valido: {error}") from error
    match = pattern.search(pack["sourceUrl"])
    if pattern.groups != 1 or match is None or not match.group(1).isdigit():
        raise AcquisitionError(f"{source_id}: il pattern latestVersion deve trovare in sourceUrl un solo gruppo di cifre")
    return str(rule["page"]), pattern


def read_page(url: str) -> str:
    """A publisher page (HTTPS only, bounded), as text."""
    opener = urllib.request.build_opener(HttpsOnlyRedirects(False))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"})
    with opener.open(request, timeout=60) as response:
        if urllib.parse.urlparse(response.geturl()).scheme != "https":
            raise AcquisitionError(f"URL finale non ammesso: {response.geturl()}")
        body = response.read(MAX_VERSION_PAGE_BYTES + 1)
    if len(body) > MAX_VERSION_PAGE_BYTES:
        raise AcquisitionError(f"pagina oltre {MAX_VERSION_PAGE_BYTES} byte: {url}")
    return body.decode("utf-8", errors="replace")


def latest_source_url(pack: dict[str, Any], fetch_page: Any = read_page) -> tuple[str, dict[str, Any]]:
    """``sourceUrl`` with the highest version the publisher page lists (``latestVersion``), and what was found.
    The page is untrusted: only the digits of the reviewed group change; an unreadable page or one listing no version
    keeps the registered URL."""
    page, pattern = version_rule(pack)
    url = pack["sourceUrl"]
    match = pattern.search(url)
    assert match is not None
    recorded = match.group(1)
    record: dict[str, Any] = {"page": page, "recorded": recorded}
    try:
        text = fetch_page(page)
    except (AcquisitionError, OSError, ValueError, http.client.HTTPException) as error:
        record["error"] = log_safe(f"{type(error).__name__}: {error}")[:300]
        record["used"] = recorded
        return url, record
    listed = sorted({found for found in pattern.findall(text) if isinstance(found, str) and found.isdigit()}, key=int)
    record["listed"] = listed[-5:]
    best = max([recorded, *listed], key=int)
    record["used"] = best
    return url[:match.start(1)] + best + url[match.end(1):], record


class HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_http: bool) -> None:
        self.allow_http = allow_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        scheme = urllib.parse.urlparse(newurl).scheme
        if scheme != "https" and not (self.allow_http and scheme == "http"):
            raise AcquisitionError(f"redirect rifiutato verso {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(
    url: str, destination: Path, *, allow_http: bool = False, attempts: int = 6, max_bytes: int | None = None,
) -> dict[str, Any]:
    """Stream ``url`` to ``destination`` under the byte cap (MAX_DOWNLOAD_BYTES, or ``max_bytes``: the reviewed limit of
    a large archive, build_gtfs_packs.REVIEWED_LARGE_ARCHIVES), resuming a dropped connection with a Range request."""
    limit = MAX_DOWNLOAD_BYTES if max_bytes is None else max_bytes
    destination.parent.mkdir(parents=True, exist_ok=True)
    opener = urllib.request.build_opener(HttpsOnlyRedirects(allow_http))
    written = 0
    final_url = url
    for attempt in range(attempts):
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        if written:
            headers["Range"] = f"bytes={written}-"
        request = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(request, timeout=90) as response:
                final_url = response.geturl()
                scheme = urllib.parse.urlparse(final_url).scheme
                if scheme != "https" and not (allow_http and scheme == "http"):
                    raise AcquisitionError(f"URL finale non ammesso: {final_url}")
                if written and response.status != 206:
                    # The server ignores Range: download again from the first byte.
                    written = 0
                with destination.open("ab" if written else "wb") as output:
                    while True:
                        chunk = response.read(1 << 16)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > limit:
                            raise AcquisitionError(f"download oltre {limit} byte: {url}")
                        output.write(chunk)
            break
        except (http.client.IncompleteRead, ConnectionError, TimeoutError, urllib.error.URLError) as error:
            if isinstance(error, urllib.error.HTTPError):
                # A busy server (the access point answers 503 at times) is asked again a little later; any other
                # HTTP status is final.
                if error.code not in RETRYABLE_STATUS or attempt == attempts - 1:
                    raise AcquisitionError(f"download fallito {url}: {error}") from error
                print(f"  HTTP {error.code} da {url}: nuovo tentativo {attempt + 1}", flush=True)
                time.sleep(RETRY_DELAY_SECONDS * (attempt + 1))
                continue
            if attempt == attempts - 1 or not destination.exists():
                raise AcquisitionError(f"download fallito {url}: {error}") from error
            written = destination.stat().st_size
            print(f"  ripresa {attempt + 1} di {url} da {written} byte", flush=True)
    if written == 0:
        raise AcquisitionError(f"download vuoto: {url}")
    # Hashed in blocks: the archive is never held in memory whole.
    digest = hashlib.sha256()
    with destination.open("rb") as stored:
        for block in iter(lambda: stored.read(1 << 20), b""):
            digest.update(block)
    return {"url": url, "finalUrl": final_url, "bytes": written, "sha256": digest.hexdigest()}


def acquire(packs: list[dict[str, Any]], out: Path, *, keep_going: bool = False) -> dict[str, Any]:
    """Download (and convert) every pack into ``out/input``.  With ``keep_going`` a source that cannot be downloaded,
    corroborated or converted is recorded under ``failed`` (source -> reason) and left out, and the others go on
    (``tools/build_transit_packs.py`` keeps its previous pack); without it the first failure stops the acquisition."""
    downloads = out / "downloads"
    inputs = out / "input"
    inputs.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"packs": {}, "failed": {}}
    by_url: dict[str, tuple[Path, dict[str, Any]]] = {}
    converted: dict[str, tuple[Path, dict[str, Any]]] = {}
    for pack in packs:
        source_id = pack["sourceId"]
        try:
            url = pack["sourceUrl"]
            version: dict[str, Any] | None = None
            if "latestVersion" in pack:
                url, version = latest_source_url(pack)
                print(f"VERSION {source_id} {log_safe(json.dumps(version, ensure_ascii=False, sort_keys=True))}", flush=True)
            print(f"ACQUIRE {source_id} {url}", flush=True)
            if url not in by_url:
                target = downloads / hashlib.sha256(url.encode()).hexdigest()[:16]
                record = download(url, target, allow_http=pack.get("transport") == "http")
                mirror = pack.get("corroborateWith")
                if mirror:
                    copy = downloads / (target.name + ".mirror")
                    mirrored = download(mirror, copy)
                    if mirrored["sha256"] != record["sha256"]:
                        raise AcquisitionError(
                            f"{source_id}: la copia HTTP ({record['sha256']}) differisce dal mirror HTTPS {mirror} ({mirrored['sha256']})"
                        )
                    record["corroboratedBy"] = {"url": mirror, "sha256": mirrored["sha256"]}
                    copy.unlink()
                by_url[url] = (target, record)
            target, record = by_url[url]
            asset_name = f"{source_id}.zip"
            entry: dict[str, Any] = {"download": record}
            if version is not None:
                entry["sourceUrl"] = url
                entry["version"] = version
            if pack["format"] == "netex":
                if url not in converted:
                    gtfs = downloads / (target.name + ".gtfs.zip")
                    conversion = netex_to_gtfs.convert(target, gtfs, source_label=pack.get("operator", source_id))
                    converted[url] = (gtfs, conversion)
                gtfs, conversion = converted[url]
                entry["conversion"] = conversion
                shutil.copyfile(gtfs, inputs / asset_name)
            else:
                if not zipfile.is_zipfile(target):
                    raise AcquisitionError(f"{source_id}: il download non è un archivio ZIP")
                shutil.copyfile(target, inputs / asset_name)
            report["packs"][source_id] = entry
            print(f"  {json.dumps(entry, ensure_ascii=False, sort_keys=True)}", flush=True)
        except (AcquisitionError, netex_to_gtfs.ConversionError, OSError, zipfile.BadZipFile) as error:
            if not keep_going:
                raise
            report["failed"][source_id] = f"{type(error).__name__}: {error}"
            print(f"  {source_id}: NON acquisito ({log_safe(error)}); resta il pack precedente", flush=True)
    return report


def source_manifests(packs: list[dict[str, Any]], report: dict[str, Any], generated_at: str) -> dict[str, dict[str, Any]]:
    """One source manifest per asset directory, in the registry order, for tools/build_gtfs_packs.py."""
    manifests: dict[str, dict[str, Any]] = {}
    for pack in packs:
        directory = pack["directory"]
        manifest = manifests.setdefault(directory, {
            "schemaVersion": 4,
            "generatedAt": generated_at,
            "purpose": (
                "Offline timetable packs of regional railways and city networks"
                + (" (personal builds only)" if directory == "gtfs-personal" else "")
            ),
            "packs": [],
        })
        acquired = report["packs"].get(pack["sourceId"], {})
        download_record = acquired.get("download", {})
        entry = {
            "sourceId": pack["sourceId"],
            "asset": f"{directory}/{pack['sourceId']}.zip",
            "sourceUrl": acquired.get("sourceUrl", pack["sourceUrl"]),
            "accessMode": "OPEN_DIRECT" if pack.get("transport", "https") == "https" else "GATEWAY_ONLY",
            "attribution": pack["attribution"],
            "licence": pack["licence"],
            "licenceEvidence": pack.get("licenceEvidence", ""),
            "kind": pack["kind"],
            "distribution": pack["distribution"],
            "notes": pack["notes"],
            "acquisition": {
                "format": pack["format"],
                "transport": pack.get("transport", "https"),
                "downloadSha256": download_record.get("sha256"),
                "downloadBytes": download_record.get("bytes"),
                "finalUrl": download_record.get("finalUrl"),
                **({"corroboratedBy": download_record["corroboratedBy"]} if "corroboratedBy" in download_record else {}),
                **({"httpReason": pack["httpReason"]} if pack.get("httpReason") else {}),
                **({"converter": "tools/netex_to_gtfs.py", "conversion": acquired["conversion"]["counts"]} if "conversion" in acquired else {}),
            },
        }
        if pack.get("minValidDays") is not None:
            entry["minValidDays"] = pack["minValidDays"]
        manifest["packs"].append(entry)
    return manifests


NAP_ASSET_URL = "https://www.cciss.it/nap/mmtis/public/api/v1/download/blob/Asset/{asset}/checkedResource"


def validate_netex(asset: str, reference: Path, out: Path, start: str) -> dict[str, Any]:
    """Convert one NAP asset and compare it with a reference GTFS of the same operator (tools/compare_gtfs.py)."""
    import compare_gtfs
    from datetime import date

    download_record = download(NAP_ASSET_URL.format(asset=asset), out / f"nap-{asset}.xml.gz")
    conversion = netex_to_gtfs.convert(out / f"nap-{asset}.xml.gz", out / f"nap-{asset}.gtfs.zip", source_label=f"NAP asset {asset}")
    begin = date.fromisoformat(start)
    comparison = compare_gtfs.compare(
        compare_gtfs.Feed(out / f"nap-{asset}.gtfs.zip", begin, 42),
        compare_gtfs.Feed(reference, begin, 42),
    )
    return {"download": download_record, "conversion": conversion, "comparison": comparison}


def print_directory(directory: Path, nonce: str | None = None, exclude: frozenset[str] = frozenset()) -> None:
    """Every file under ``directory`` as base64 lines in the job log (artifact downloads are not reachable from the
    development container), framed by a random nonce that no earlier step can know (audit A7-02, P1)::

        BINARIO_BEGIN <nonce>
        BINARIO_FILE path size sha256
        BINARIO_B64 path chunk
        BINARIO_END path
        BINARIO_DONE <nonce> <files>

    ``tools/apply_ci_gtfs_refresh.py`` accepts exactly one such frame per job log, from this print step only (the
    frame format lives in ``tools/ci_log_frames.py``).  ``exclude`` names top-level subdirectories left out of the log
    (``gtfs-personal`` unless the dispatch asks for it: the job logs of this public repository are public, see
    SOURCE_POLICY.md)."""
    for name in sorted(exclude):
        if (directory / name).is_dir():
            print(f"Non stampata: {name}/ (input del workflow print_personal_packs disattivato)", flush=True)
    ci_log_frames.print_directory(directory, nonce, exclude)


def selection_from(text: str) -> tuple[bool, list[str] | None, list[str] | None]:
    """``validate-netex``, ``build=all`` or ``build=id1,id2`` (the packs of this registry) and ``refresh-core=all`` or
    ``refresh-core=id1,id2`` (the core packs of ``app/src/main/assets/gtfs/``, ``tools/refresh_core_gtfs.py``) from the
    workflow input; an empty list means every pack."""
    validate = False
    build: list[str] | None = None
    refresh_core: list[str] | None = None
    for token in text.replace(";", " ").split():
        if token == "validate-netex":
            validate = True
        elif token.startswith("build="):
            value = token.removeprefix("build=")
            build = [] if value == "all" else [item for item in value.split(",") if item]
        elif token.startswith("refresh-core="):
            value = token.removeprefix("refresh-core=")
            refresh_core = [] if value == "all" else [item for item in value.split(",") if item]
            if not value or (value != "all" and not refresh_core):
                raise AcquisitionError(f"refresh-core senza pack: {token!r}")
        else:
            raise AcquisitionError(f"token non riconosciuto: {token!r}")
    return validate, build, refresh_core


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--registry", type=Path, default=REGISTRY)
    parser.add_argument("--only", action="append", default=[], help="sourceId da acquisire (ripetibile); default: tutti i pack non candidati")
    parser.add_argument("--keep-going", action="store_true",
                        help="una fonte non scaricabile o non convertibile è registrata in acquisition.json e saltata")
    parser.add_argument("--generated-at")
    parser.add_argument("--validate-netex", metavar="ASSET", help="converte un asset NAP e lo confronta con --reference")
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--print-dir", type=Path, help="stampa i file della directory in base64 nel log")
    parser.add_argument("--exclude", action="append", default=[], metavar="SUBDIR",
                        help="con --print-dir: sottodirectory di primo livello da non stampare (ripetibile)")
    parser.add_argument(
        "--selection",
        help="testo dell'input del workflow: 'validate-netex', 'build=all' o 'build=id,id', 'refresh-core=all' o 'refresh-core=id,id'",
    )
    args = parser.parse_args(argv)
    if args.print_dir:
        print_directory(args.print_dir, exclude=frozenset(args.exclude))
        return 0
    if args.selection is not None:
        try:
            validate, build, refresh_core = selection_from(args.selection)
        except AcquisitionError as error:
            print("ERRORE selezione: " + log_safe(error), file=sys.stderr)
            return 1
        print(json.dumps({"validate": validate, "build": build, "refreshCore": refresh_core}))
        return 0
    if args.out is None or args.generated_at is None:
        parser.error("--out e --generated-at sono obbligatori")
    if args.validate_netex:
        if args.reference is None:
            parser.error("--validate-netex richiede --reference")
        args.out.mkdir(parents=True, exist_ok=True)
        result = validate_netex(args.validate_netex, args.reference, args.out, args.generated_at)
        print("NETEX_VALIDATION " + json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    try:
        packs = load_registry(args.registry)
        # Without --only (build=all) every pack already in the app; a candidate only when named.
        selected = [pack for pack in packs if pack["sourceId"] in set(args.only)] if args.only else \
            [pack for pack in packs if not pack.get("candidate")]
        unknown = set(args.only) - {pack["sourceId"] for pack in packs}
        if unknown:
            raise AcquisitionError(f"sourceId non registrati: {', '.join(sorted(unknown))}")
        args.out.mkdir(parents=True, exist_ok=True)
        report = acquire(selected, args.out, keep_going=args.keep_going)
        (args.out / "acquisition.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        manifests = source_manifests(selected, report, args.generated_at)
        (args.out / "manifests").mkdir(exist_ok=True)
        for directory, manifest in manifests.items():
            (args.out / "manifests" / f"{directory}.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
    except (AcquisitionError, netex_to_gtfs.ConversionError, OSError, zipfile.BadZipFile) as error:
        for line in str(error).split("\n"):
            print("ERRORE acquisizione: " + log_safe(line), file=sys.stderr)
        return 1
    print(json.dumps({"packs": len(selected), "directories": sorted(manifests)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
