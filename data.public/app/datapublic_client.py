"""
datapublic_client.py – shared client for the data.public.lu (uData) REST API
============================================================================

One place that knows the API, used by both the GUI
(``dataPublic_keyword_upload_ManagerGUI.py``) and the command line tool
(``data.public_add_keywords.py``).

It covers:

* authentication check           GET  /me/
* dataset read / search / write  GET|POST|PUT /datasets/...
* file upload (chunked)          POST /datasets/{id}/upload/
* resources (links + metadata)   POST|PUT /datasets/{id}/resources/...

and – importantly for validation – the *vocabulary* endpoints of the API,
which return the values that are actually accepted when filling in dataset
metadata:

* GET /datasets/licenses/         list of {id, title, url, ...}
* GET /datasets/frequencies/      list of {id, label}
* GET /datasets/resource_types/   list of {id, label}   (main, documentation, ...)
* GET /datasets/extensions/       list of allowed file extensions
* GET /datasets/schemas/          list of resource schemas
* GET /datasets/badges/           dict of badge kind -> label
* GET /tags/suggest/?q=           tag suggestions        [{text}]
* GET /spatial/zones/suggest/?q=  spatial zone suggestions [{id, code, level, name}]
* GET /datasets/suggest/formats/?q=  format suggestions   [{text}]
* GET /datasets/suggest/mime/?q=     mime suggestions     [{text}]
* GET /organizations/suggest/?q=  organisation suggestions
* GET /datasets/suggest/?q=       dataset suggestions

Requirements: Python 3.8+, ``pip install requests``.
"""

from __future__ import annotations

import math
import mimetypes
import os
import re
from pathlib import Path
from uuid import uuid4

import requests

API_ENDPOINT = "https://data.public.lu/api/1/"
PAGE_SIZE = 100
TIMEOUT = 30
CHUNK_SIZE = 10 * 1024 * 1024  # 10 MB parts, as required by the upload endpoint


# ---------------------------------------------------------------------------
# Fallback vocabularies
# ---------------------------------------------------------------------------
# Used only when the API cannot be reached (offline validation). They mirror
# what GET /datasets/resource_types/ and /datasets/extensions/ return.

FALLBACK_RESOURCE_TYPES = {
    "main": "Fichier principal",
    "documentation": "Documentation",
    "update": "Mise à jour",
    "api": "API",
    "code": "Dépôt de code",
    "other": "Autre",
}

# Common extension -> (format label, mime). The authoritative list of allowed
# extensions comes from GET /datasets/extensions/; this map only provides
# mime types for the chunked upload.
EXT_TO_MIME = {
    ".csv": "text/csv", ".json": "application/json", ".geojson": "application/geo+json",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".svg": "image/svg+xml", ".html": "text/html", ".htm": "text/html",
    ".xml": "application/xml", ".pdf": "application/pdf", ".txt": "text/plain",
    ".zip": "application/zip", ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel", ".shp": "application/vnd.shp", ".gpkg": "application/geopackage+sqlite3",
    ".kml": "application/vnd.google-earth.kml+xml", ".kmz": "application/vnd.google-earth.kmz",
}

# Resource "format" labels offered by the uploader (validated against
# /datasets/suggest/formats/ and /datasets/extensions/ at runtime).
SUPPORTED_FORMATS = {
    "CSV": "text/csv", "JSON": "application/json", "GEOJSON": "application/geo+json",
    "JPG": "image/jpeg", "PNG": "image/png", "HTML": "text/html", "XML": "application/xml",
    "PDF": "application/pdf", "ZIP": "application/zip", "XLSX": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "SHP": "application/vnd.shp", "OTHER": "application/octet-stream", "URL": "url",
}

EXT_TO_FORMAT = {
    ".csv": "CSV", ".json": "JSON", ".geojson": "GEOJSON", ".jpg": "JPG", ".jpeg": "JPG",
    ".png": "PNG", ".gif": "PNG", ".html": "HTML", ".htm": "HTML", ".xml": "XML",
    ".pdf": "PDF", ".zip": "ZIP", ".xlsx": "XLSX", ".xls": "XLSX", ".shp": "SHP",
}

# When adding a link (URL) to a dataset, the platform stores it as
# filetype "remote" with format "url" (LINK_FORMAT); the resource type is
# chosen by the user and defaults to "other".
LINK_FORMAT = "url"
LINK_DEFAULT_TYPE = "other"


# ---------------------------------------------------------------------------
# Small pure helpers (shared by GUI and CLI)
# ---------------------------------------------------------------------------

def clean(value):
    """Convert table values (CSV / Excel / pandas) into clean strings."""
    if value is None:
        return ""
    if isinstance(value, float) and value != value:  # NaN
        return ""
    return str(value).strip()


def normalise_tags(raw_tags):
    """uData may return tags as strings or as objects; always return strings."""
    tags = []
    for tag in raw_tags or []:
        if isinstance(tag, str):
            tags.append(tag)
        elif isinstance(tag, dict):
            name = tag.get("name") or tag.get("label") or tag.get("id")
            if name:
                tags.append(str(name))
    return tags


def parse_keywords(text):
    """Split 'a, b; c' into ['a', 'b', 'c'] (empty entries dropped)."""
    return [k.strip() for k in re.split(r"[,;\n]", text or "") if k.strip()]


def merge_tags(existing, additions):
    """Return (combined, actually_added); case-insensitive duplicate check."""
    seen = {t.strip().casefold() for t in existing}
    added = []
    for kw in additions:
        key = kw.strip().casefold()
        if key and key not in seen:
            seen.add(key)
            added.append(kw.strip())
    return list(existing) + added, added


def extract_dataset_ref(text):
    """Accept an ID, a slug or a full data.public.lu dataset URL."""
    text = (text or "").strip().rstrip("/")
    if not text:
        return ""
    if text.startswith("http"):
        text = text.split("?")[0].split("#")[0].rstrip("/")
        text = text.split("/")[-1]
    return text


def human_size(n):
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def count_resources(ds):
    """Number of files of a dataset, if the API response tells us."""
    res = ds.get("resources") if isinstance(ds, dict) else None
    if isinstance(res, list):
        return len(res)
    if isinstance(res, dict) and isinstance(res.get("total"), int):
        return res["total"]
    return ""


def _fold(text):
    """Lower-case and strip accents, so 'Mise à jour' matches 'mise a jour'."""
    import unicodedata
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).casefold()


def normalise_resource_type(value, known=None):
    """Map user input (id, label, French label, legacy 0-5 number) to a
    resource-type id. ``known`` is the {id: label} dict from the API."""
    value = clean(value).lower()
    if value.endswith(".0") and value[:-2].isdigit():  # Excel numbers
        value = value[:-2]
    known = known or FALLBACK_RESOURCE_TYPES
    if value in known:
        return value
    by_label = {_fold(label): rid for rid, label in known.items()}
    folded = _fold(value)
    if folded in by_label:
        return by_label[folded]
    numeric = {"0": "main", "1": "documentation", "2": "update",
               "3": "api", "4": "code", "5": "other"}
    if value in numeric:
        return numeric[value]
    raise ValueError(f"Invalid resource type '{value}' "
                     f"(allowed: {', '.join(sorted(known))})")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class ApiError(Exception):
    """An API call failed; carries the HTTP status (if any) and body."""

    def __init__(self, message, status=None, body=""):
        super().__init__(message)
        self.status = status
        self.body = body


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class DataPublicClient:
    """Thin, session-based wrapper around the data.public.lu API.

    The API key goes in the ``X-API-KEY`` header. Read endpoints work without
    a key; write endpoints (POST/PUT/upload) need a key with the right
    permissions.
    """

    def __init__(self, api_key="", base_url=API_ENDPOINT, timeout=TIMEOUT):
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        if api_key:
            self.session.headers["X-API-KEY"] = api_key
        self._vocab = {}  # cache for the vocabulary endpoints

    # ------------------------------------------------------------------ low
    def _url(self, path):
        return self.base_url + path.lstrip("/")

    def _request(self, method, path, **kwargs):
        kwargs.setdefault("timeout", self.timeout)
        try:
            resp = self.session.request(method, self._url(path), **kwargs)
        except requests.RequestException as exc:
            raise ApiError(f"Network error calling {method} {path}: {exc}") from exc
        if not resp.ok:
            raise ApiError(f"{method} {path} -> HTTP {resp.status_code}: {resp.text[:500]}",
                           status=resp.status_code, body=resp.text)
        return resp

    def _get_json(self, path, **kwargs):
        return self._request("GET", path, **kwargs).json()

    @staticmethod
    def _json_or_raw(resp):
        try:
            return resp.json()
        except ValueError:
            return {"raw_response": resp.text}

    # ------------------------------------------------------- auth / lookup
    def me(self):
        """The authenticated user (GET /me/). Raises ApiError(401) on bad key."""
        return self._get_json("me/")

    def get_dataset(self, ref):
        """One dataset by id or slug."""
        return self._get_json(f"datasets/{extract_dataset_ref(ref)}/")

    def iter_datasets(self, **params):
        """Yield all datasets matching the filters, following pagination."""
        page = 1
        params = dict(params)
        params.setdefault("page_size", PAGE_SIZE)
        while True:
            params["page"] = page
            payload = self._get_json("datasets/", params=params)
            items = payload.get("data", [])
            for ds in items:
                yield ds
            if not items or not payload.get("next_page"):
                return
            page += 1

    def list_org_datasets(self, org_id):
        return list(self.iter_datasets(organization=org_id))

    def get_organization(self, ref):
        return self._get_json(f"organizations/{extract_dataset_ref(ref)}/")

    # --------------------------------------------------------- vocabularies
    def _cached(self, key, path):
        if key not in self._vocab:
            self._vocab[key] = self._get_json(path)
        return self._vocab[key]

    def licenses(self):
        """[{id, title, url, ...}] – the license ids accepted on datasets."""
        return self._cached("licenses", "datasets/licenses/")

    def frequencies(self):
        """[{id, label}] – the update-frequency ids accepted on datasets."""
        return self._cached("frequencies", "datasets/frequencies/")

    def resource_types(self):
        """[{id, label}] – the resource types (main, documentation, ...)."""
        return self._cached("resource_types", "datasets/resource_types/")

    def extensions(self):
        """[str] – file extensions allowed for uploads (no dot)."""
        return self._cached("extensions", "datasets/extensions/")

    def schemas(self):
        return self._cached("schemas", "datasets/schemas/")

    def badges(self):
        """{kind: label} – dataset badges."""
        return self._cached("badges", "datasets/badges/")

    def resource_type_map(self):
        """{id: label} from the API (fallback to the built-in map on error)."""
        try:
            return {t["id"]: t.get("label") or t["id"] for t in self.resource_types()}
        except (ApiError, KeyError, TypeError):
            return dict(FALLBACK_RESOURCE_TYPES)

    def license_ids(self):
        try:
            return [l["id"] for l in self.licenses()]
        except (ApiError, KeyError, TypeError):
            return []

    def frequency_ids(self):
        try:
            return [f["id"] for f in self.frequencies()]
        except (ApiError, KeyError, TypeError):
            return []

    # ------------------------------------------------------------- suggest
    def suggest_tags(self, q, limit=20):
        """[{text}] – existing tags on the platform, for autocomplete."""
        if not q:
            return []
        data = self._get_json("tags/suggest/", params={"q": q, "size": limit})
        return data if isinstance(data, list) else []

    def suggest_zones(self, q, limit=20):
        """[{id, code, level, name}] – spatial zones, e.g. 'country:lu',
        'lu:commune:0304'."""
        if not q:
            return []
        data = self._get_json("spatial/zones/suggest/", params={"q": q, "size": limit})
        return data if isinstance(data, list) else []

    def suggest_formats(self, q, limit=20):
        data = self._get_json("datasets/suggest/formats/", params={"q": q, "size": limit})
        return data if isinstance(data, list) else []

    def suggest_mime(self, q, limit=20):
        data = self._get_json("datasets/suggest/mime/", params={"q": q, "size": limit})
        return data if isinstance(data, list) else []

    def suggest_orgs(self, q, limit=20):
        data = self._get_json("organizations/suggest/", params={"q": q, "size": limit})
        return data if isinstance(data, list) else []

    def suggest_datasets(self, q, limit=20):
        data = self._get_json("datasets/suggest/", params={"q": q, "size": limit})
        return data if isinstance(data, list) else []

    # ----------------------------------------------------------- validation
    def validate_license(self, value):
        value = clean(value)
        if not value:
            return ""  # license is optional on the API
        known = self.license_ids()
        if known and value not in known:
            return f"Unknown license '{value}' (available: {', '.join(known)})"
        return ""

    def validate_frequency(self, value):
        value = clean(value)
        if not value:
            return ""
        known = self.frequency_ids()
        if known and value not in known:
            return f"Unknown frequency '{value}' (available: {', '.join(known)})"
        return ""

    def validate_resource_type(self, value):
        try:
            normalise_resource_type(value, self.resource_type_map())
            return ""
        except ValueError as exc:
            return str(exc)

    def validate_extension(self, file_name):
        """Warn when the file extension is not in GET /datasets/extensions/."""
        ext = Path(clean(file_name)).suffix.lower().lstrip(".")
        if not ext:
            return "The file has no extension"
        try:
            allowed = {e.lower().lstrip(".") for e in self.extensions()}
        except ApiError:
            return ""
        if allowed and ext not in allowed:
            return f"Extension '.{ext}' is not in the platform's allowed list"
        return ""

    def mime_for_file(self, file_name):
        ext = Path(clean(file_name)).suffix.lower()
        return EXT_TO_MIME.get(ext) or mimetypes.guess_type(file_name)[0] or "application/octet-stream"

    def format_for_file(self, file_name):
        """(format label, mime) suggested for a file, from its extension."""
        ext = Path(clean(file_name)).suffix.lower()
        fmt = EXT_TO_FORMAT.get(ext, "OTHER")
        return fmt, SUPPORTED_FORMATS.get(fmt, "application/octet-stream")

    def validate_zone(self, zone_id):
        """Zone ids look like 'country:lu' or 'lu:commune:0304'."""
        zone_id = clean(zone_id)
        if not zone_id:
            return ""
        if not re.match(r"^[a-z0-9_-]+:[a-z0-9_-]+(:[a-z0-9_-]+)?$", zone_id, re.I):
            return f"Zone id '{zone_id}' does not look like '<level>:<code>' (e.g. 'country:lu')"
        return ""

    # -------------------------------------------------------------- writes
    def create_dataset(self, payload):
        """POST /datasets/ – payload keys: title, description, license, tags,
        acronym, frequency, private, organization and/or owner, ..."""
        return self._request("POST", "datasets/", json=payload).json()

    def update_dataset(self, ds_id, fields):
        """PUT /datasets/{id}/ with only the fields to change."""
        return self._request("PUT", f"datasets/{extract_dataset_ref(ds_id)}/",
                             json=fields).json()

    def update_tags(self, ds_id, add=None, remove=None, session_tags=None):
        """GET the dataset, merge tag changes, PUT the new list back.

        Returns (added, removed, new_tags). ``session_tags`` lets callers
        pass an already-fetched tag list to avoid the extra GET.
        """
        current = normalise_tags(session_tags) if session_tags is not None \
            else normalise_tags(self.get_dataset(ds_id).get("tags"))
        rem_keys = {t.strip().casefold() for t in (remove or [])}
        kept = [t for t in current if t.strip().casefold() not in rem_keys]
        removed = [t for t in current if t.strip().casefold() in rem_keys]
        combined, added = merge_tags(kept, add or [])
        if added or removed:
            result = self.update_dataset(ds_id, {"tags": combined})
            new_tags = normalise_tags(result.get("tags", combined))
            return added, removed, new_tags
        return [], [], current

    def update_resource(self, ds_id, resource_id, metadata):
        return self._request(
            "PUT", f"datasets/{extract_dataset_ref(ds_id)}/resources/{resource_id}/",
            json=metadata).json()

    def add_link(self, ds_id, url, title="", description="", res_type=LINK_DEFAULT_TYPE,
                 fmt=LINK_FORMAT):
        """POST a remote (URL) resource to a dataset.

        On data.public.lu a link is stored as ``filetype: "remote"`` with
        ``format: "url"`` (see e.g. the Sketchfab link on
        /datasets/3d-reconstruction-of-a-clacivula-via-photogrammetry/).
        The resource type is freely chosen from the platform's resource
        types (GET /datasets/resource_types/) and defaults to "other".
        """
        url = clean(url)
        if not url.startswith(("http://", "https://")):
            raise ApiError(f"Invalid URL: {url}")
        payload = {"title": clean(title), "description": clean(description),
                   "url": url, "type": clean(res_type) or LINK_DEFAULT_TYPE,
                   "filetype": "remote", "format": (clean(fmt) or LINK_FORMAT).lower()}
        return self._request(
            "POST", f"datasets/{extract_dataset_ref(ds_id)}/resources/",
            json=payload).json()

    def upload_file(self, ds_id, file_path, on_progress=None):
        """Chunked upload (POST /datasets/{id}/upload/), then set the resource
        metadata. Returns the created resource dict. Raises ApiError."""
        ds_id = extract_dataset_ref(ds_id)
        file_path = Path(clean(file_path))
        if not file_path.is_file():
            raise ApiError(f"File not found: {file_path}")

        upload_url_path = f"datasets/{ds_id}/upload/"
        file_size = file_path.stat().st_size
        parts = max(1, math.ceil(file_size / CHUNK_SIZE))
        upload_uuid = str(uuid4())
        mime = self.mime_for_file(file_path.name)

        def progress(current, total, message=""):
            if on_progress:
                on_progress(current, total, message)

        progress(0, parts, f"Starting upload: {file_path.name} "
                            f"({file_size:,} bytes, {parts} part(s))")
        last_data = None
        with file_path.open("rb") as handle:
            chunk_index, chunk_offset = 0, 0
            while True:
                chunk = handle.read(CHUNK_SIZE)
                if not chunk:
                    break
                progress(chunk_index, parts,
                         f"Uploading {file_path.name}: part {chunk_index + 1} of {parts}")
                resp = self._request(
                    "POST", upload_url_path,
                    data={"partindex": str(chunk_index), "partbyteoffset": str(chunk_offset),
                          "chunksize": str(len(chunk)), "totalparts": str(parts),
                          "size": str(file_size), "filename": file_path.name,
                          "uuid": upload_uuid},
                    files={"file": (file_path.name, chunk, mime)},
                    timeout=(30, 1800))
                last_data = self._json_or_raw(resp)
                chunk_index += 1
                chunk_offset += len(chunk)
                progress(chunk_index, parts,
                         f"Uploaded {file_path.name}: part {chunk_index} of {parts}")
                if parts == 1:
                    # single-part upload: the request itself is the complete
                    # upload, do NOT send a second POST to finalise
                    break

        resource_id = self._resource_id(last_data)
        if parts > 1:
            progress(parts, parts, f"All chunks uploaded for {file_path.name}. Finalizing...")
            resp = self._request(
                "POST", upload_url_path,
                data={"uuid": upload_uuid, "filename": file_path.name,
                      "size": str(file_size), "totalparts": str(parts)},
                timeout=60)
            last_data = self._json_or_raw(resp)
            resource_id = self._resource_id(last_data)
        if not resource_id:
            raise ApiError("Upload succeeded but the API returned no resource id. "
                           f"Response: {last_data}")
        progress(parts, parts, f"Completed: {file_path.name}")
        return resource_id, last_data

    def set_resource_metadata(self, ds_id, resource_id, res_type=None, fmt=None,
                              title=None, description=None):
        """PUT the metadata (type/format/title/description) of an uploaded file."""
        metadata = {}
        if res_type is not None:
            metadata["type"] = normalise_resource_type(res_type, self.resource_type_map())
        if fmt:
            metadata["format"] = clean(fmt).upper()
        if clean(title):
            metadata["title"] = clean(title)
        if clean(description):
            metadata["description"] = clean(description)
        if not metadata:
            return None
        return self.update_resource(ds_id, resource_id, metadata)

    @staticmethod
    def _resource_id(data):
        if not isinstance(data, dict):
            return None
        if data.get("id"):
            return data["id"]
        resource = data.get("resource")
        if isinstance(resource, dict) and resource.get("id"):
            return resource["id"]
        return None

    # ------------------------------------------------- dataset payload build
    def build_dataset_payload(self, changes):
        """Validate a metadata ``changes`` dict and return the PUT payload.

        Recognised keys: title, acronym, description, license, frequency,
        frequency_date, private, tags, spatial ({zones, granularity, geom}),
        temporal_coverage ({start, end}), contact_point ({name, email}),
        extras. Raises ValueError with all problems joined if invalid.
        """
        errors = []
        payload = {}
        for key, value in changes.items():
            if value is None:
                continue
            if key == "license":
                err = self.validate_license(value)
                if err:
                    errors.append(err)
                else:
                    payload["license"] = clean(value)
            elif key == "frequency":
                err = self.validate_frequency(value)
                if err:
                    errors.append(err)
                else:
                    payload["frequency"] = clean(value)
            elif key == "tags":
                payload["tags"] = normalise_tags(value)
            elif key == "spatial":
                spatial = value if isinstance(value, dict) else {}
                zones = [clean(z) for z in (spatial.get("zones") or []) if clean(z)]
                for z in zones:
                    err = self.validate_zone(z)
                    if err:
                        errors.append(err)
                payload["spatial"] = {
                    "zones": zones,
                    "granularity": clean(spatial.get("granularity")),
                    "geom": spatial.get("geom"),
                }
            elif key == "temporal_coverage":
                tc = value if isinstance(value, dict) else {}
                payload["temporal_coverage"] = {
                    "start": clean(tc.get("start")), "end": clean(tc.get("end"))}
            elif key == "contact_point":
                cp = value if isinstance(value, dict) else {}
                payload["contact_point"] = {"name": clean(cp.get("name")),
                                            "email": clean(cp.get("email"))}
            elif key in ("title", "acronym", "description", "frequency_date",
                         "extras", "private", "page", "organization", "owner"):
                payload[key] = value
            else:
                errors.append(f"Unknown dataset field '{key}'")
        if errors:
            raise ValueError("; ".join(errors))
        return payload


def read_input_table(path):
    """Read a CSV / XLSX / XLS table and return a list of {column: text}."""
    import csv
    import io

    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Input file not found: {p}")
    ext = p.suffix.lower()
    if ext == ".csv":
        text = p.read_text(encoding="utf-8-sig")
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;|\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(io.StringIO(text), dialect=dialect)
        headers = [(h or "").strip() for h in (reader.fieldnames or [])]
        rows = [{(k or "").strip(): clean(v) for k, v in r.items()
                 if k is not None and not isinstance(v, list)} for r in reader]
    elif ext in (".xlsx", ".xls"):
        try:
            import pandas as pd
        except ImportError as exc:
            raise RuntimeError("Reading Excel files needs pandas and openpyxl:\n"
                               "    pip install pandas openpyxl") from exc
        engine = "openpyxl" if ext == ".xlsx" else "xlrd"
        df = pd.read_excel(p, engine=engine, keep_default_na=False)
        df.columns = [str(c).strip() for c in df.columns]
        headers = list(df.columns)
        rows = [{c: clean(v) for c, v in rec.items()} for rec in df.to_dict("records")]
    else:
        raise ValueError("Unsupported input file type.\n\n"
                         "Please select a CSV, XLSX, or XLS file.")
    return headers, rows


def resolve_table_path(file_name, data_folder):
    """File names from an input table are looked up in the data folder
    (only the file name is used). An absolute path that exists is kept."""
    file_name = clean(file_name)
    if not file_name:
        return ""
    candidate = Path(file_name)
    if candidate.is_absolute() and candidate.is_file():
        return str(candidate)
    if data_folder:
        return os.path.join(os.path.abspath(data_folder), os.path.basename(file_name))
    return file_name


# ---------------------------------------------------------------------------
# Self-check: run this file directly to verify the connection to the API
# ---------------------------------------------------------------------------

def _self_check():
    """Read-only smoke test against the public API (no key needed).

    Run:  python datapublic_client.py [--api-key KEY]
    With a key (or DATAPUBLIC_API_KEY set) the authenticated GET /me/ is
    checked too. Exit code 0 = all checks passed.
    """
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Smoke-test the connection to the data.public.lu API.")
    parser.add_argument("--api-key", default=os.environ.get("DATAPUBLIC_API_KEY", ""),
                        help="API key (or env DATAPUBLIC_API_KEY) – enables the /me/ check")
    args = parser.parse_args()

    client = DataPublicClient(api_key=args.api_key)
    print(f"data.public.lu API self-check  ({client.base_url}, read-only)\n")

    failures = 0

    def check(label, func, describe):
        nonlocal failures
        try:
            result = func()
            print(f"  ok    {label:<38} {describe(result)}")
        except ApiError as exc:
            failures += 1
            print(f"  FAIL  {label:<38} HTTP {exc.status}: {str(exc)[:120]}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"  FAIL  {label:<38} {type(exc).__name__}: {exc}")

    check("GET /site/", lambda: client._get_json("site/"),
          lambda s: f"{s.get('title')!r}, {s.get('metrics', {}).get('datasets')} datasets")
    check("GET /datasets/licenses/", client.licenses,
          lambda v: f"{len(v)} licenses ({', '.join(l['id'] for l in v[:4])}, …)")
    check("GET /datasets/frequencies/", client.frequencies,
          lambda v: f"{len(v)} frequencies ({', '.join(f['id'] for f in v[:4])}, …)")
    check("GET /datasets/resource_types/", client.resource_types,
          lambda v: f"{len(v)} types ({', '.join(t['id'] for t in v)})")
    check("GET /datasets/extensions/", client.extensions,
          lambda v: f"{len(v)} allowed extensions ({', '.join(v[:6])}, …)")
    check("GET /datasets/badges/", client.badges,
          lambda v: f"{len(v)} badges ({', '.join(v)})")
    check("GET /tags/suggest/?q=met", lambda: client.suggest_tags("met"),
          lambda v: f"{len(v)} suggestions ({', '.join(i['text'] for i in v[:4])}, …)")
    check("GET /spatial/zones/suggest/?q=lu", lambda: client.suggest_zones("lu"),
          lambda v: f"{len(v)} zones ({', '.join(z['id'] for z in v)})")
    check("GET /datasets/suggest/formats/?q=cs", lambda: client.suggest_formats("cs"),
          lambda v: f"{len(v)} formats ({', '.join(i['text'] for i in v)})")
    check("GET /organizations/suggest/?q=stat", lambda: client.suggest_orgs("stat"),
          lambda v: f"{len(v)} orgs ({', '.join(o.get('acronym') or o.get('name', '') for o in v)})")

    def first_dataset():
        for ds in client.iter_datasets(page_size=1):
            return ds
        raise ApiError("no datasets returned")
    check("GET /datasets/?page_size=1", first_dataset,
          lambda d: f"example: {d['title'][:60]!r}")

    if args.api_key:
        check("GET /me/  (authenticated)", client.me,
              lambda m: f"logged in as {m.get('slug')} ({m.get('id')})")
    else:
        print("  --    GET /me/                        skipped (no API key; write operations need one)")

    print()
    if failures:
        print(f"{failures} check(s) FAILED.")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(_self_check())
