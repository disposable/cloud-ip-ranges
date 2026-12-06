#!/usr/bin/env python3
"""
Update DuckDB history with current IP range crawl results.

- Tracks when each CIDR was first seen per provider
- Marks CIDRs as "retired" when removed from source
- Removes retired CIDRs after 4 weeks
- Injects still-within-window retired CIDRs back into JSON/CSV/TXT outputs
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import ipaddress
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb

RETIREMENT_WEEKS = 4
# DuckDB 2 migration phase 1: keep newly created history files readable by
# DuckDB 1.5 while all writers are being upgraded. Existing files keep the
# storage version they were created with regardless of this setting.
DUCKDB_STORAGE_COMPATIBILITY_VERSION = "v1.5.6"


def _write_text_atomic(path: Path, content: str) -> None:
    """Write content to path atomically via a sibling temp file + rename.

    An interruption mid-write must never leave a truncated provider file
    behind — these files are consumed by downstream tooling and users.
    """
    tmp_path = path.with_name(path.name + ".tmp")
    try:
        tmp_path.write_text(content)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def count_ipv4_addresses(cidr_list: list[str]) -> int:
    """Calculate total number of IPv4 addresses in a list of CIDRs."""
    total = 0
    for cidr in cidr_list:
        if isinstance(cidr, str) and "." in cidr:
            try:
                network = ipaddress.IPv4Network(cidr, strict=False)
                total += network.num_addresses
            except (ValueError, ipaddress.AddressValueError):
                continue
    return total


def count_ipv6_64_subnets(cidr_list: list[str]) -> int:
    """
    Calculate total number of /64 subnets represented by IPv6 prefixes.
    A /64 is the standard IPv6 subnet size. Larger prefixes contain more /64s.
    Example: /32 contains 2^32 /64 subnets, /48 contains 2^16 /64 subnets.
    """
    total = 0
    for cidr in cidr_list:
        if isinstance(cidr, str) and ":" in cidr:
            try:
                network = ipaddress.IPv6Network(cidr, strict=False)
                if network.prefixlen <= 64:
                    # Number of /64s in this prefix: 2^(64 - prefixlen)
                    total += 2 ** (64 - network.prefixlen)
                else:
                    # Prefix is smaller than /64 (e.g., /128), count as 1
                    total += 1
            except (ValueError, ipaddress.AddressValueError):
                continue
    return total


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


def open_db(db_path: Path) -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(str(db_path), config={"storage_compatibility_version": DUCKDB_STORAGE_COMPATIBILITY_VERSION})
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cidr_history (
            provider_id  VARCHAR NOT NULL,
            cidr         VARCHAR NOT NULL,
            first_seen   TIMESTAMPTZ NOT NULL,
            last_seen    TIMESTAMPTZ NOT NULL,
            retired_at   TIMESTAMPTZ,
            PRIMARY KEY (provider_id, cidr)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS provider_last_changed (
            provider_id       VARCHAR PRIMARY KEY,
            provider_name     VARCHAR NOT NULL,
            last_changed_at   TIMESTAMPTZ NOT NULL,
            last_crawled_at   TIMESTAMPTZ NOT NULL,
            ipv4_count        INTEGER NOT NULL DEFAULT 0,
            ipv6_count        INTEGER NOT NULL DEFAULT 0,
            retired_ipv4_count INTEGER NOT NULL DEFAULT 0,
            retired_ipv6_count INTEGER NOT NULL DEFAULT 0,
            ipv4_ip_count     INTEGER NOT NULL DEFAULT 0,
            ipv6_64_count     BIGINT NOT NULL DEFAULT 0,
            retired_ipv4_ip_count INTEGER NOT NULL DEFAULT 0,
            retired_ipv6_64_count BIGINT NOT NULL DEFAULT 0,
            method            VARCHAR,
            source            VARCHAR,
            ipv4_hash         VARCHAR,
            ipv6_hash         VARCHAR
        )
    """)

    # Migration: Add new columns for IP counts if they don't exist (pre-2025-04 schema)
    # Note: DuckDB doesn't support constraints in ALTER TABLE ADD COLUMN
    conn.execute("""
        ALTER TABLE provider_last_changed
        ADD COLUMN IF NOT EXISTS ipv4_ip_count INTEGER DEFAULT 0
    """)
    conn.execute("""
        ALTER TABLE provider_last_changed
        ADD COLUMN IF NOT EXISTS ipv6_64_count BIGINT DEFAULT 0
    """)
    conn.execute("""
        ALTER TABLE provider_last_changed
        ADD COLUMN IF NOT EXISTS retired_ipv4_ip_count INTEGER DEFAULT 0
    """)
    conn.execute("""
        ALTER TABLE provider_last_changed
        ADD COLUMN IF NOT EXISTS retired_ipv6_64_count BIGINT DEFAULT 0
    """)
    # Ensure NULL values are set to 0 for existing rows
    conn.execute("""
        UPDATE provider_last_changed
        SET ipv4_ip_count = 0 WHERE ipv4_ip_count IS NULL
    """)
    conn.execute("""
        UPDATE provider_last_changed
        SET ipv6_64_count = 0 WHERE ipv6_64_count IS NULL
    """)
    conn.execute("""
        UPDATE provider_last_changed
        SET retired_ipv4_ip_count = 0 WHERE retired_ipv4_ip_count IS NULL
    """)
    conn.execute("""
        UPDATE provider_last_changed
        SET retired_ipv6_64_count = 0 WHERE retired_ipv6_64_count IS NULL
    """)

    # Drop old column name if exists (from intermediate development versions)
    try:
        conn.execute("""
            ALTER TABLE provider_last_changed
            DROP COLUMN IF EXISTS retired_ipv6_ip_count
        """)
    except Exception:
        pass  # Column may not exist, that's fine

    return conn


def _hash(cidrs: list[str]) -> str:
    return hashlib.sha256(",".join(sorted(cidrs)).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Bulk history reconciliation (all providers in one transaction)
# ---------------------------------------------------------------------------


def _write_current_cidrs_csv(providers: list[dict]) -> str | None:
    """
    Write all (provider_id, cidr) pairs to a temp CSV file.
    Returns the file path, or None if there are no rows.
    DuckDB's native CSV reader is orders of magnitude faster than executemany
    or unnest parameter binding for large datasets.
    """
    rows_exist = any(p.get("ipv4") or p.get("ipv6") for p in providers)
    if not rows_exist:
        return None

    fd, path = tempfile.mkstemp(suffix=".csv", prefix="cidr_history_")
    with os.fdopen(fd, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["provider_id", "cidr"])
        for p in providers:
            pid = p["provider_id"]
            for cidr in p.get("ipv4", []):
                if isinstance(cidr, str):
                    writer.writerow([pid, cidr])
            for cidr in p.get("ipv6", []):
                if isinstance(cidr, str):
                    writer.writerow([pid, cidr])
    return path


def reconcile_all_providers(
    conn: duckdb.DuckDBPyConnection,
    providers: list[dict],  # list of {provider_id, ipv4, ipv6}
    now: datetime,
) -> dict[str, tuple[list[tuple[str, datetime]], list[tuple[str, datetime]]]]:
    """
    Reconcile all providers against cidr_history in a single transaction.
    Returns {provider_id: (retired_v4, retired_v6)}.
    """
    cutoff = now - timedelta(weeks=RETIREMENT_WEEKS)

    # Write all current CIDRs to a temp CSV then bulk-load via DuckDB's native reader.
    # This is orders of magnitude faster than executemany or unnest parameter binding
    # for large datasets (547K rows loads in ~1s vs 90s with Python-side serialization).
    tmp_csv = _write_current_cidrs_csv(providers)

    conn.execute("BEGIN")

    # Load current state into a temp table using DuckDB's fast CSV reader
    conn.execute("DROP TABLE IF EXISTS current_cidrs")
    if tmp_csv:
        conn.execute(f"CREATE TEMP TABLE current_cidrs AS SELECT * FROM read_csv('{tmp_csv}', columns={{'provider_id': 'VARCHAR', 'cidr': 'VARCHAR'}})")
        os.unlink(tmp_csv)
    else:
        conn.execute("CREATE TEMP TABLE current_cidrs (provider_id VARCHAR NOT NULL, cidr VARCHAR NOT NULL)")

    # 1. Insert truly new CIDRs (not seen before at all)
    conn.execute(f"""
        INSERT INTO cidr_history (provider_id, cidr, first_seen, last_seen, retired_at)
        SELECT c.provider_id, c.cidr, '{now.isoformat()}', '{now.isoformat()}', NULL
        FROM current_cidrs c
        LEFT JOIN cidr_history h ON h.provider_id = c.provider_id AND h.cidr = c.cidr
        WHERE h.cidr IS NULL
    """)

    # 2. Re-activate previously retired CIDRs that are back
    conn.execute(f"""
        UPDATE cidr_history SET last_seen = '{now.isoformat()}', retired_at = NULL
        WHERE retired_at IS NOT NULL
        AND (provider_id, cidr) IN (SELECT provider_id, cidr FROM current_cidrs)
    """)

    # 3. Update last_seen for continuing active CIDRs
    conn.execute(f"""
        UPDATE cidr_history SET last_seen = '{now.isoformat()}'
        WHERE retired_at IS NULL
        AND (provider_id, cidr) IN (SELECT provider_id, cidr FROM current_cidrs)
    """)

    # 4. Mark removed CIDRs as retired
    conn.execute(f"""
        UPDATE cidr_history SET retired_at = '{now.isoformat()}'
        WHERE retired_at IS NULL
        AND (provider_id, cidr) NOT IN (SELECT provider_id, cidr FROM current_cidrs)
    """)

    # 5. Purge CIDRs beyond the retention window
    conn.execute(f"""
        DELETE FROM cidr_history
        WHERE retired_at IS NOT NULL AND retired_at < '{cutoff.isoformat()}'
    """)

    conn.execute("COMMIT")

    # Fetch all still-valid retired CIDRs grouped by provider
    retired_rows = conn.execute("""
        SELECT provider_id, cidr, retired_at
        FROM cidr_history
        WHERE retired_at IS NOT NULL
        ORDER BY provider_id
    """).fetchall()

    result: dict[str, tuple[list, list]] = {}
    for pid, cidr, retired_at in retired_rows:
        if pid not in result:
            result[pid] = ([], [])
        if ":" in cidr:
            result[pid][1].append((cidr, retired_at))
        else:
            result[pid][0].append((cidr, retired_at))

    return result


def _active_cidrs(data: dict) -> tuple[list[str], list[str]]:
    """
    Return the provider-published (ipv4, ipv6) lists, excluding CIDRs that were
    injected back into the output file by patch_json(). Those carry a
    "retired_at" marker in the details lists and must not be treated as
    currently published — otherwise reconciliation would reactivate them and
    they would never age out of the retention window.
    """
    retired = {d["address"] for d in (*data.get("details_ipv4", []), *data.get("details_ipv6", [])) if isinstance(d, dict) and "retired_at" in d}
    v4 = [c for c in data.get("ipv4", []) if c not in retired]
    v6 = [c for c in data.get("ipv6", []) if c not in retired]
    return v4, v6


# ---------------------------------------------------------------------------
# Provider metadata tracking
# ---------------------------------------------------------------------------


def update_all_provider_metadata(
    conn: duckdb.DuckDBPyConnection,
    providers: list[dict],
    retired_by_provider: dict,
    now: datetime,
) -> None:
    """Update provider_last_changed for all providers in one transaction."""
    conn.execute("BEGIN")

    for p in providers:
        pid = p["provider_id"]
        pname = p.get("provider", pid)
        v4 = p.get("ipv4", [])
        v6 = p.get("ipv6", [])
        method = p.get("method")
        raw_src = p.get("source", "")
        if isinstance(raw_src, list):
            source = raw_src[0] if raw_src else ""
        else:
            source = raw_src or ""

        new_v4_hash = _hash(v4)
        new_v6_hash = _hash(v6)
        retired = retired_by_provider.get(pid, ([], []))
        rv4, rv6 = len(retired[0]), len(retired[1])

        # Calculate IPv4 IP counts and IPv6 /64 counts
        ipv4_ip_count = count_ipv4_addresses(v4)
        ipv6_64_count = count_ipv6_64_subnets(v6)
        retired_ipv4_ip_count = count_ipv4_addresses([cidr for cidr, _ in retired[0]])
        retired_ipv6_64_count = count_ipv6_64_subnets([cidr for cidr, _ in retired[1]])

        row = conn.execute(
            "SELECT last_changed_at, ipv4_hash, ipv6_hash FROM provider_last_changed WHERE provider_id = ?",
            [pid],
        ).fetchone()

        if row:
            last_changed_at = row[0]
            if new_v4_hash != row[1] or new_v6_hash != row[2]:
                last_changed_at = now
            conn.execute(
                """
                UPDATE provider_last_changed SET
                    provider_name=?, last_changed_at=?, last_crawled_at=?,
                    ipv4_count=?, ipv6_count=?,
                    retired_ipv4_count=?, retired_ipv6_count=?,
                    ipv4_ip_count=?, ipv6_64_count=?,
                    retired_ipv4_ip_count=?, retired_ipv6_64_count=?,
                    method=?, source=?, ipv4_hash=?, ipv6_hash=?
                WHERE provider_id=?
                """,
                [
                    pname,
                    last_changed_at,
                    now,
                    len(v4),
                    len(v6),
                    rv4,
                    rv6,
                    ipv4_ip_count,
                    ipv6_64_count,
                    retired_ipv4_ip_count,
                    retired_ipv6_64_count,
                    method,
                    source,
                    new_v4_hash,
                    new_v6_hash,
                    pid,
                ],
            )
        else:
            conn.execute(
                """
                INSERT INTO provider_last_changed
                    (provider_id, provider_name, last_changed_at, last_crawled_at,
                     ipv4_count, ipv6_count, retired_ipv4_count, retired_ipv6_count,
                     ipv4_ip_count, ipv6_64_count, retired_ipv4_ip_count, retired_ipv6_64_count,
                     method, source, ipv4_hash, ipv6_hash)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                [
                    pid,
                    pname,
                    now,
                    now,
                    len(v4),
                    len(v6),
                    rv4,
                    rv6,
                    ipv4_ip_count,
                    ipv6_64_count,
                    retired_ipv4_ip_count,
                    retired_ipv6_64_count,
                    method,
                    source,
                    new_v4_hash,
                    new_v6_hash,
                ],
            )

    conn.execute("COMMIT")


# ---------------------------------------------------------------------------
# Output file patching
# ---------------------------------------------------------------------------


def patch_json(
    json_path: Path,
    retired_v4: list[tuple[str, datetime]],
    retired_v6: list[tuple[str, datetime]],
) -> None:
    with open(json_path) as f:
        data = json.load(f)

    retired_now = {cidr for cidr, _ in retired_v4} | {cidr for cidr, _ in retired_v6}

    # Drop injected entries that aged out of the retention window. They carry a
    # "retired_at" marker in details_* but are no longer tracked by the DB —
    # without pruning they would linger forever since --only-if-changed may not
    # rewrite the file.
    changed = False
    stale: set[str] = set()
    for det_key in ("details_ipv4", "details_ipv6"):
        details = data.get(det_key)
        if not details:
            continue
        kept = []
        for d in details:
            if isinstance(d, dict) and "retired_at" in d and d.get("address") not in retired_now:
                stale.add(d.get("address"))
            else:
                kept.append(d)
        if len(kept) != len(details):
            changed = True
            if kept:
                data[det_key] = kept
            else:
                data.pop(det_key, None)

    if stale:
        for key in ("ipv4", "ipv6"):
            pruned = [c for c in data.get(key, []) if c not in stale]
            if len(pruned) != len(data.get(key, [])):
                data[key] = pruned
                changed = True

    active_v4 = set(data.get("ipv4", []))
    active_v6 = set(data.get("ipv6", []))

    det_v4: dict[str, dict] = {d["address"]: d for d in data.get("details_ipv4", [])}
    det_v6: dict[str, dict] = {d["address"]: d for d in data.get("details_ipv6", [])}

    for cidr, retired_at in retired_v4:
        if cidr not in active_v4:
            data.setdefault("ipv4", []).append(cidr)
            det_v4[cidr] = {"address": cidr, "retired_at": retired_at.isoformat()}
            changed = True

    for cidr, retired_at in retired_v6:
        if cidr not in active_v6:
            data.setdefault("ipv6", []).append(cidr)
            det_v6[cidr] = {"address": cidr, "retired_at": retired_at.isoformat()}
            changed = True

    if changed:
        if det_v4:
            data["details_ipv4"] = list(det_v4.values())
        if det_v6:
            data["details_ipv6"] = list(det_v6.values())
        _write_text_atomic(json_path, json.dumps(data, indent=2) + "\n")


def patch_csv(
    csv_path: Path,
    retired_v4: list[tuple[str, datetime]],
    retired_v6: list[tuple[str, datetime]],
    extras: dict[str, dict[str, str]] | None = None,
) -> None:
    if not csv_path.exists():
        return

    with open(csv_path, newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or ["Type", "Address"]
        rows = list(reader)

    # Drop retired rows that aged out of the retention window (no longer
    # tracked by the DB) — otherwise they accumulate in the file forever.
    retired_now = {cidr for cidr, _ in retired_v4} | {cidr for cidr, _ in retired_v6}
    pruned_rows = [r for r in rows if not (r.get("RetiredAt") and r.get("Address") not in retired_now)]
    pruned = len(pruned_rows) != len(rows)
    rows = pruned_rows

    existing = {r["Address"] for r in rows}

    # Ensure RetiredAt column exists
    has_retired_col = "RetiredAt" in fieldnames
    if not has_retired_col:
        fieldnames = [*list(fieldnames), "RetiredAt"]

    new_rows = []
    for cidr, retired_at in retired_v4 + retired_v6:
        if cidr not in existing:
            row = {"Type": "IPv6" if ":" in cidr else "IPv4", "Address": cidr, "RetiredAt": retired_at.isoformat()}
            if extras and cidr in extras:
                row.update(extras[cidr])
            # Copy remaining fields from first row template if available
            if rows:
                for key in fieldnames:
                    if key not in row:
                        row[key] = rows[0].get(key, "")
            new_rows.append(row)

    if not new_rows and not pruned and has_retired_col:
        return

    updated = [{**r, "RetiredAt": r.get("RetiredAt", "")} for r in rows] + new_rows

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(updated)
    _write_text_atomic(csv_path, buf.getvalue())


def patch_txt(
    txt_path: Path,
    retired_v4: list[tuple[str, datetime]],
    retired_v6: list[tuple[str, datetime]],
    active_v4: list[str] | None = None,
    active_v6: list[str] | None = None,
) -> None:
    if not txt_path.exists():
        return

    # TXT has no retired markers — a CIDR line that is neither currently
    # published nor within the retirement window is a stale injection.
    keep_cidrs = {cidr for cidr, _ in retired_v4 + retired_v6}
    keep_cidrs.update(active_v4 or [])
    keep_cidrs.update(active_v6 or [])

    with open(txt_path) as f:
        lines = f.read().splitlines()

    kept: list[str] = []
    dropped = 0
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and s not in keep_cidrs:
            dropped += 1
            continue
        kept.append(line)

    existing = {line.strip() for line in kept if line.strip() and not line.startswith("#")}
    to_add = [cidr for cidr, _ in retired_v4 + retired_v6 if cidr not in existing]

    if not dropped and not to_add:
        return

    kept.extend(to_add)
    _write_text_atomic(txt_path, "\n".join(kept) + "\n")


# ---------------------------------------------------------------------------
# all-providers.* patching
# ---------------------------------------------------------------------------


def patch_all_providers(
    data_dir: Path,
    all_retired: dict[str, list[tuple[str, datetime]]],
    *,
    flat_layout: bool = False,
) -> None:
    json_path = data_dir / "all-providers.json"
    if flat_layout:
        # misc/ keeps all formats in a single directory
        csv_path = data_dir / "all-providers.csv"
        txt_path = data_dir / "all-providers.txt"
    else:
        csv_path = data_dir.parent / "csv" / "all-providers.csv"
        txt_path = data_dir.parent / "txt" / "all-providers.txt"

    # Flatten: cidr -> (earliest retired_at, [provider_ids])
    retired_map: dict[str, tuple[datetime, list[str]]] = {}
    for provider_id, entries in all_retired.items():
        for cidr, retired_at in entries:
            if cidr not in retired_map:
                retired_map[cidr] = (retired_at, [provider_id])
            else:
                existing_at, providers = retired_map[cidr]
                providers.append(provider_id)
                if retired_at < existing_at:
                    retired_map[cidr] = (retired_at, providers)

    if not retired_map:
        return

    # Active (published) CIDRs of the merged file, needed by patch_txt below to
    # distinguish stale injected lines from live ranges. Snapshot them from the
    # JSON *before* retired entries are injected.
    active_v4: list[str] = []
    active_v6: list[str] = []

    if json_path.exists():
        with open(json_path) as f:
            data = json.load(f)

        active_v4 = list(data.get("ipv4", []))
        active_v6 = list(data.get("ipv6", []))
        active_set = set(active_v4) | set(active_v6)
        ip_providers: dict = data.get("ip_providers", {})

        # Keep retired CIDRs in dedicated fields instead of mixing them into the
        # published ipv4/ipv6 arrays - consumers must be able to distinguish
        # them from live ranges. Rebuilt from scratch each run so entries that
        # aged out of the retention window are pruned even if the file was not
        # regenerated by the crawler.
        retired_ip_providers: dict[str, list[str]] = {}
        for cidr, (_retired_at, providers) in retired_map.items():
            if cidr in active_set:
                continue
            retired_ip_providers[cidr] = sorted(providers)

        retired_v4 = sorted(c for c in retired_ip_providers if ":" not in c)
        retired_v6 = sorted(c for c in retired_ip_providers if ":" in c)

        # ip_providers maps merged networks -> providers; drop entries that no
        # longer correspond to an active range (e.g. retired CIDRs injected by
        # earlier versions or aged out since).
        pruned_ip_providers = {c: p for c, p in ip_providers.items() if c in active_set}

        changed = len(pruned_ip_providers) != len(ip_providers) or data.get("retired_ipv4") != retired_v4 or data.get("retired_ipv6") != retired_v6
        if changed:
            data["ip_providers"] = pruned_ip_providers
            data["retired_ipv4"] = retired_v4
            data["retired_ipv6"] = retired_v6
            data["retired_ip_providers"] = retired_ip_providers
            data["retired_ipv4_count"] = len(retired_v4)
            data["retired_ipv6_count"] = len(retired_v6)
            _write_text_atomic(json_path, json.dumps(data, indent=2) + "\n")

    if csv_path.exists():
        rv4 = [(c, r) for c, (r, _) in retired_map.items() if ":" not in c]
        rv6 = [(c, r) for c, (r, _) in retired_map.items() if ":" in c]
        extras = {c: {"Providers": ";".join(sorted(providers))} for c, (_, providers) in retired_map.items()}
        patch_csv(csv_path, rv4, rv6, extras=extras)

    if txt_path.exists():
        if not active_v4 and not active_v6 and not json_path.exists():
            # No JSON to derive the active set from: keep the file's current
            # CIDR lines so nothing is wrongly pruned.
            for line in txt_path.read_text().splitlines():
                s = line.strip()
                if s and not s.startswith("#"):
                    (active_v6 if ":" in s else active_v4).append(s)

        rv4 = [(c, r) for c, (r, _) in retired_map.items() if ":" not in c]
        rv6 = [(c, r) for c, (r, _) in retired_map.items() if ":" in c]
        patch_txt(txt_path, rv4, rv6, active_v4=active_v4, active_v6=active_v6)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="meta/history.duckdb")
    parser.add_argument("--json-dir", default="json")
    parser.add_argument("--misc-dir", default="misc")
    args = parser.parse_args()

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    now = datetime.now(tz=timezone.utc)
    json_dir = Path(args.json_dir)
    misc_dir = Path(args.misc_dir)

    conn = open_db(db_path)

    # Load all provider data from disk
    providers: list[dict] = []
    provider_paths: dict[str, tuple[Path, Path, Path]] = {}  # pid -> (json, csv, txt)
    active_by_pid: dict[str, tuple[list[str], list[str]]] = {}  # pid -> published cidrs
    misc_pids: set[str] = set()

    for search_dir in [json_dir, misc_dir]:
        if not search_dir.exists():
            continue
        for json_path in sorted(search_dir.glob("*.json")):
            if json_path.stem == "all-providers" or json_path.stem.endswith("-details"):
                continue
            with open(json_path) as f:
                data = json.load(f)
            v4_active, v6_active = _active_cidrs(data)
            pid = data.get("provider_id", json_path.stem)
            providers.append({**data, "provider_id": pid, "ipv4": v4_active, "ipv6": v6_active})
            active_by_pid[pid] = (v4_active, v6_active)
            if search_dir == misc_dir:
                misc_pids.add(pid)
            if search_dir == json_dir:
                csv_path = json_dir.parent / "csv" / json_path.with_suffix(".csv").name
                txt_path = json_dir.parent / "txt" / json_path.with_suffix(".txt").name
            else:
                csv_path = search_dir / json_path.with_suffix(".csv").name
                txt_path = search_dir / json_path.with_suffix(".txt").name
            provider_paths[pid] = (json_path, csv_path, txt_path)

    total_cidrs = sum(len(p.get("ipv4", [])) + len(p.get("ipv6", [])) for p in providers)
    print(
        f"Processing {len(providers)} providers, {total_cidrs:,} total CIDRs...",
        flush=True,
    )

    # Single-transaction bulk reconciliation
    retired_by_provider = reconcile_all_providers(conn, providers, now)

    # Update provider metadata
    update_all_provider_metadata(conn, providers, retired_by_provider, now)

    conn.close()
    print(f"DB updated: {db_path}", flush=True)

    # Patch output files. Run for every provider with files — not just those
    # with retired rows — so entries that aged out of the retention window get
    # pruned from json/csv/txt outputs.
    all_retired_flat: dict[str, list[tuple[str, datetime]]] = {}
    misc_retired_flat: dict[str, list[tuple[str, datetime]]] = {}
    for pid in sorted(set(provider_paths) | set(retired_by_provider)):
        rv4, rv6 = retired_by_provider.get(pid, ([], []))
        paths = provider_paths.get(pid)
        if paths is None:
            # Provider has retired rows in the DB but no output files (removed
            # from the source list or failed before first successful write).
            if rv4 or rv6:
                print(f"  {pid}: retired CIDRs in DB but no output files, skipping patch", flush=True)
            continue
        json_path, csv_path, txt_path = paths
        patch_json(json_path, rv4, rv6)
        patch_csv(csv_path, rv4, rv6)
        av4, av6 = active_by_pid.get(pid, ([], []))
        patch_txt(txt_path, rv4, rv6, active_v4=av4, active_v6=av6)
        if rv4 or rv6:
            if pid in misc_pids:
                misc_retired_flat[pid] = rv4 + rv6
            else:
                all_retired_flat[pid] = rv4 + rv6
            print(f"  {pid}: {len(rv4)} retired IPv4, {len(rv6)} retired IPv6", flush=True)

    if all_retired_flat and json_dir.exists():
        patch_all_providers(json_dir, all_retired_flat)
    if misc_retired_flat and misc_dir.exists():
        patch_all_providers(misc_dir, misc_retired_flat, flat_layout=True)

    print("Done.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
