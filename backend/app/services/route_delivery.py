"""路线坐标交付服务。

负责迁徙路线所需的坐标交付表：原格式受理、修复版替换、版本对比、
中断恢复、归档查看和坐标更正。数据落在与模块记录同一个 SQLite 文件里，
文件本体落在 ``runtime/delivery_files``，先落盘再登记，保证进程中断后
仍能看出实际完成了哪些步骤。
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterable
import uuid

from app.store import store

DELIVERY_STATUS_OPEN = "已受理"
DELIVERY_STATUS_PENDING = "替换待确认"
DELIVERY_STATUS_REPLACED = "已替换"
DELIVERY_STATUS_CORRECTED = "已更正"

DELIVERY_FIELDS = [
    "设备编号",
    "点号",
    "经度",
    "纬度",
    "采样范围",
    "备注说明",
]


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _delivery_root() -> Path:
    root = Path(os.environ.get("WORKBENCH_DELIVERY_DIR", "runtime/delivery_files"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def _connect() -> sqlite3.Connection:
    db = sqlite3.connect(store.path, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=15000")
    return db


@contextmanager
def _transaction():
    """写事务：受理号、版本、点和草稿引用要么一起可见，要么都不可见。"""
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def _init_schema() -> None:
    db = _connect()
    try:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS route_delivery_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                acceptance_no TEXT UNIQUE NOT NULL,
                route_code TEXT NOT NULL,
                individual TEXT NOT NULL DEFAULT '',
                draft_id INTEGER,
                status TEXT NOT NULL,
                adopted_version_id INTEGER,
                pending_version_id INTEGER,
                latest_correction_id INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS route_delivery_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER NOT NULL,
                label TEXT NOT NULL,
                kind TEXT NOT NULL,
                filename TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size INTEGER NOT NULL,
                stage TEXT NOT NULL,
                error TEXT,
                point_count INTEGER NOT NULL DEFAULT 0,
                legacy_quoted INTEGER NOT NULL DEFAULT 0,
                correction_no TEXT,
                created_at TEXT NOT NULL,
                adopted_at TEXT,
                UNIQUE(batch_id, sha256)
            );
            CREATE TABLE IF NOT EXISTS route_delivery_points (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                version_id INTEGER NOT NULL,
                device_no TEXT NOT NULL,
                point_no TEXT NOT NULL,
                longitude TEXT NOT NULL,
                latitude TEXT NOT NULL,
                sample_range TEXT NOT NULL,
                remark TEXT,
                raw_longitude TEXT,
                raw_latitude TEXT,
                UNIQUE(version_id, device_no, point_no)
            );
            CREATE TABLE IF NOT EXISTS route_delivery_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER NOT NULL,
                version_id INTEGER,
                step TEXT NOT NULL,
                detail TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_delivery_versions_batch
                ON route_delivery_versions(batch_id);
            CREATE INDEX IF NOT EXISTS idx_delivery_points_version
                ON route_delivery_points(version_id);
            """
        )
        db.commit()
    finally:
        db.close()


def _ensure_legacy_column() -> None:
    db = _connect()
    try:
        columns = {
            row["name"] for row in db.execute("PRAGMA table_info(route_delivery_versions)")
        }
        if "legacy_quoted" not in columns:
            db.execute(
                "ALTER TABLE route_delivery_versions"
                " ADD COLUMN legacy_quoted INTEGER NOT NULL DEFAULT 0"
            )
            db.commit()
    finally:
        db.close()


_init_schema()
_ensure_legacy_column()


def _event(db: sqlite3.Connection, batch_id: int, version_id: int | None, step: str,
           detail: str = "") -> None:
    db.execute(
        "INSERT INTO route_delivery_events(batch_id, version_id, step, detail, created_at)"
        " VALUES (?,?,?,?,?)",
        (batch_id, version_id, step, detail, _now()),
    )


def _hard_stop(code: int = 70) -> None:
    """模拟保存文件后进程被直接终止（不执行清理，不回滚已提交的数据）。"""
    os._exit(code)


def _maybe_crash(request: Any) -> None:
    trigger = (
        request.query_params.get("crash")
        or request.headers.get("X-Simulate-Crash")
        or ""
    ).lower()
    if trigger in {"after-save", "after_save", "save", "1", "true"} or os.environ.get(
        "ROUTE_DELIVERY_CRASH_AFTER_SAVE"
    ) in {"1", "true", "yes"}:
        _hard_stop()


def _safe_name(filename: str) -> str:
    name = Path(str(filename or "delivery.csv")).name.strip() or "delivery.csv"
    name = re.sub(r"[^\w.\-()（）一-鿿]+", "_", name)
    return name[:180]


def _store_bytes(batch_id: int, filename: str, data: bytes) -> tuple[str, str, int]:
    digest = hashlib.sha256(data).hexdigest()
    folder = _delivery_root() / str(batch_id)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{digest[:12]}_{_safe_name(filename)}"
    temp = folder / f".{uuid.uuid4().hex}.part"
    with open(temp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, target)
    try:
        dir_fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
    return str(target), digest, len(data)


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


# ---------------------------------------------------------------------------
# 解析与坐标规范化
# ---------------------------------------------------------------------------
_DEVICE_KEYS = {"设备编号", "设备号", "设备", "device_no", "device", "deviceno"}
_POINT_KEYS = {"点号", "点编号", "点位编号", "采样点号", "point_no", "point", "pointno"}
_LON_KEYS = {"经度", "longitude", "lon", "lng"}
_LAT_KEYS = {"纬度", "latitude", "lat"}
_COORD_KEYS = {"经纬度", "坐标", "coordinate", "coordinates", "coord"}
_RANGE_KEYS = {"采样范围", "采样区间", "样本范围", "sample_range", "range", "采样段"}
_REMARK_KEYS = {"备注", "备注说明", "remark", "note", "comment"}
_ID_KEYS = {"id", "序号", "记录编号"}
_TIME_KEYS = {"记录时间", "采样时间", "时间", "record_time", "time"}
_NUMBER = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")


class DeliveryError(ValueError):
    """交付表无法解析或校验不通过。"""


def _header_key(value: str) -> str:
    return re.sub(r"[\s﻿]+", "", str(value)).strip().lower()


def _find_column(headers: list[str], aliases: set[str]) -> int | None:
    normalized = [_header_key(item) for item in headers]
    for index, key in enumerate(normalized):
        if key in aliases:
            return index
    return None


def _strip_protection(value: str) -> tuple[str, bool]:
    """去掉旧导出留下的文本保护前缀，返回 (文本, 是否旧格式)。"""
    text = value.strip()
    legacy = False
    if text.startswith(("'", "’")):
        text = text[1:].strip()
        legacy = True
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        text = text[1:-1].strip()
    return text, legacy


def clean_coordinate(value: Any) -> tuple[str, str, bool]:
    """返回 (原始展示值, 规范化文本, 是否旧格式保护值)。

    旧格式导出会把负数写成 ``'-70.4000``；这里识别并去掉保护前缀，
    但不改变小数位数，也不把坐标转成浮点数。
    """
    raw = "" if value is None else str(value).strip()
    text, legacy = _strip_protection(raw)
    text = text.replace("−", "-").replace("–", "-").replace("—", "-")
    text = re.sub(r"\s+", "", text)
    text = text.rstrip("°")
    if not _NUMBER.fullmatch(text):
        raise DeliveryError(f"坐标不是有效数值：{raw or '空值'}")
    return raw, text, legacy


def _decimal(text: str) -> Decimal:
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):
        raise DeliveryError(f"坐标不是有效数值：{text}") from None


def _split_combined(value: str) -> tuple[str, str]:
    text = _strip_protection(value)[0]
    parts = re.split(r"[,，;；/\s]+", text)
    parts = [part for part in parts if part]
    if len(parts) != 2:
        raise DeliveryError(f"经纬度需要同时包含经度和纬度：{value}")
    return parts[0], parts[1]


def _clean_remark(value: Any) -> str:
    text = "" if value is None else str(value).strip()
    # 备注里的表格公式按文本导出时会带一个保护前缀，读回时只去掉这一层。
    if text.startswith(("'", "’")) and text[1:].startswith(("=", "+", "-", "@")):
        text = text[1:]
    return text


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030", "utf-8"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise DeliveryError("交付表编码无法识别，请使用 UTF-8 或 GB18030")


def parse_delivery(data: bytes) -> list[dict[str, str]]:
    """解析交付表；兼容现行格式与存量的位置记录导出格式。"""
    text = _decode(data)
    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        raise DeliveryError(f"交付表不是有效的 CSV：{exc}") from None
    rows = [row for row in rows if any(str(cell).strip() for cell in row)]
    if not rows:
        raise DeliveryError("交付表为空，没有可登记的采样点")
    headers = [str(cell).strip() for cell in rows[0]]
    device_col = _find_column(headers, _DEVICE_KEYS)
    lon_col = _find_column(headers, _LON_KEYS)
    lat_col = _find_column(headers, _LAT_KEYS)
    coord_col = _find_column(headers, _COORD_KEYS)
    point_col = _find_column(headers, _POINT_KEYS)
    range_col = _find_column(headers, _RANGE_KEYS)
    remark_col = _find_column(headers, _REMARK_KEYS)
    id_col = _find_column(headers, _ID_KEYS)
    time_col = _find_column(headers, _TIME_KEYS)
    if device_col is None:
        raise DeliveryError("交付表缺少「设备编号」列")
    if coord_col is None and (lon_col is None or lat_col is None):
        raise DeliveryError("交付表缺少「经度/纬度」或「经纬度」列")

    points: list[dict[str, str]] = []
    seen: dict[tuple[str, str], dict[str, str]] = {}
    errors: list[str] = []
    for line_no, row in enumerate(rows[1:], start=2):
        def cell(index: int | None) -> str:
            if index is None or index >= len(row):
                return ""
            return str(row[index]).strip()

        device = cell(device_col)
        if not device:
            errors.append(f"第 {line_no} 行缺少设备编号")
            continue
        if point_col is not None and cell(point_col):
            point_no = cell(point_col)
        elif id_col is not None and cell(id_col):
            point_no = cell(id_col)
        else:
            point_no = f"P{line_no - 1}"
        range_value = cell(range_col) if range_col is not None else ""
        if range_col is not None and not range_value:
            errors.append(f"第 {line_no} 行缺少采样范围")
            continue
        if not range_value:
            range_value = cell(time_col) or "原始导出"
        combined_legacy = False
        if coord_col is not None:
            combined = cell(coord_col)
            combined_legacy = combined.startswith(("'", "’"))
            try:
                lon_raw, lat_raw = _split_combined(combined)
            except DeliveryError as exc:
                errors.append(f"第 {line_no} 行：{exc}")
                continue
        else:
            lon_raw, lat_raw = cell(lon_col), cell(lat_col)
        if not lon_raw.strip() and not lat_raw.strip():
            errors.append(f"第 {line_no} 行缺少经纬度")
            continue
        try:
            raw_lon, lon, lon_legacy = clean_coordinate(lon_raw)
            raw_lat, lat, lat_legacy = clean_coordinate(lat_raw)
        except DeliveryError as exc:
            errors.append(f"第 {line_no} 行：{exc}")
            continue
        # 旧的「经纬度」单列导出把保护前缀加在整格前面，拆开时已经去掉；
        # 这里把识别结果补回到两列上，便于归档时看出旧格式来源。
        if combined_legacy:
            lon_legacy = lat_legacy = True
            raw_lon, raw_lat = f"'{raw_lon}", f"'{raw_lat}"
        lon_value, lat_value = _decimal(lon), _decimal(lat)
        if not (Decimal("-180") <= lon_value <= Decimal("180")):
            errors.append(f"第 {line_no} 行经度超出 -180~180：{raw_lon}")
            continue
        if not (Decimal("-90") <= lat_value <= Decimal("90")):
            errors.append(f"第 {line_no} 行纬度超出 -90~90：{raw_lat}")
            continue
        point = {
            "device_no": device,
            "point_no": point_no,
            "longitude": lon,
            "latitude": lat,
            "sample_range": range_value,
            "remark": _clean_remark(cell(remark_col)),
            "raw_longitude": raw_lon,
            "raw_latitude": raw_lat,
            "legacy_quoted": "1" if (lon_legacy or lat_legacy) else "0",
            "line_no": str(line_no),
        }
        key = (device, point_no)
        previous = seen.get(key)
        if previous is not None:
            if (
                previous["longitude"] != lon
                or previous["latitude"] != lat
                or previous["sample_range"] != range_value
            ):
                errors.append(
                    f"第 {line_no} 行与前面的设备 {device} 点号 {point_no} 坐标或采样范围冲突"
                )
            continue
        seen[key] = point
        points.append(point)
    if errors:
        raise DeliveryError("；".join(errors[:12]))
    if not points:
        raise DeliveryError("交付表没有可登记的采样点")
    return points


# ---------------------------------------------------------------------------
# 版本与对比
# ---------------------------------------------------------------------------
def _version_points(db: sqlite3.Connection, version_id: int | None) -> list[dict[str, str]]:
    if not version_id:
        return []
    rows = db.execute(
        "SELECT device_no, point_no, longitude, latitude, sample_range, remark,"
        " raw_longitude, raw_latitude FROM route_delivery_points"
        " WHERE version_id=? ORDER BY id",
        (version_id,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["legacy_quoted"] = bool(
            str(item.get("raw_longitude") or "").startswith(("'", "’"))
            or str(item.get("raw_latitude") or "").startswith(("'", "’"))
        )
        result.append(item)
    return result


def _point_map(points: Iterable[dict[str, str]]) -> dict[tuple[str, str], dict[str, str]]:
    return {(item["device_no"], item["point_no"]): item for item in points}


def _correction_versions(db: sqlite3.Connection, batch: sqlite3.Row) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM route_delivery_versions WHERE batch_id=? AND kind='correction'"
        " AND stage='correction' ORDER BY id",
        (batch["id"],),
    ).fetchall()


def _effective_map(db: sqlite3.Connection, batch: sqlite3.Row) -> dict[tuple[str, str], dict[str, str]]:
    """采用版本叠加后续更正后的有效坐标。"""
    merged = _point_map(_version_points(db, batch["adopted_version_id"]))
    for correction in _correction_versions(db, batch):
        for key, point in _point_map(_version_points(db, correction["id"])).items():
            merged[key] = point
    return merged


def _compare_maps(
    old: dict[tuple[str, str], dict[str, str]],
    new: dict[tuple[str, str], dict[str, str]],
) -> dict[str, Any]:
    old_keys, new_keys = set(old), set(new)
    missing_keys = sorted(old_keys - new_keys)
    extra_keys = sorted(new_keys - old_keys)
    missing = []
    for key in missing_keys:
        foreign = [
            f"{device}/{point}"
            for device, point in new_keys
            if point == key[1] and device != key[0]
        ]
        missing.append({
            "device_no": key[0],
            "point_no": key[1],
            "sample_range": old[key]["sample_range"],
            "foreign_device_same_point": bool(foreign),
            "foreign_candidates": foreign,
        })
    extra = [
        {
            "device_no": key[0],
            "point_no": key[1],
            "longitude": new[key]["longitude"],
            "latitude": new[key]["latitude"],
        }
        for key in extra_keys
    ]
    changed = []
    for key in sorted(old_keys & new_keys):
        before, after = old[key], new[key]
        if (
            _decimal(before["longitude"]) != _decimal(after["longitude"])
            or _decimal(before["latitude"]) != _decimal(after["latitude"])
        ):
            changed.append({
                "device_no": key[0],
                "point_no": key[1],
                "sample_range": after["sample_range"],
                "old_longitude": before["longitude"],
                "old_latitude": before["latitude"],
                "new_longitude": after["longitude"],
                "new_latitude": after["latitude"],
                "old_raw_longitude": before.get("raw_longitude", ""),
                "old_raw_latitude": before.get("raw_latitude", ""),
                "new_raw_longitude": after.get("raw_longitude", ""),
                "new_raw_latitude": after.get("raw_latitude", ""),
                "old_legacy_quoted": bool(before.get("legacy_quoted")),
                "new_legacy_quoted": bool(after.get("legacy_quoted")),
            })
    range_changed = [
        {
            "device_no": key[0],
            "point_no": key[1],
            "old_sample_range": old[key]["sample_range"],
            "new_sample_range": new[key]["sample_range"],
        }
        for key in sorted(old_keys & new_keys)
        if old[key]["sample_range"] != new[key]["sample_range"]
    ]
    return {
        "same_keys": not missing_keys and not extra_keys,
        "missing": missing,
        "extra": extra,
        "changed": changed,
        "range_changed": range_changed,
        "equivalent": not missing_keys and not extra_keys and not changed and not range_changed,
        "old_count": len(old),
        "new_count": len(new),
        "compared_count": len(old_keys & new_keys),
    }


def _compare_versions(db: sqlite3.Connection, left_id: int, right_id: int) -> dict[str, Any]:
    left = _point_map(_version_points(db, left_id))
    right = _point_map(_version_points(db, right_id))
    result = _compare_maps(left, right)
    result["left_version_id"] = left_id
    result["right_version_id"] = right_id
    return result


def _version_summary(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "version_id": row["id"],
        "label": row["label"],
        "kind": row["kind"],
        "filename": row["filename"],
        "stage": row["stage"],
        "error": row["error"],
        "sha256": row["sha256"],
        "size": row["size"],
        "point_count": row["point_count"],
        "legacy_quoted": bool(row["legacy_quoted"]),
        "correction_no": row["correction_no"],
        "created_at": row["created_at"],
        "adopted_at": row["adopted_at"],
        "download_url": f"/api/route-deliveries/{row['batch_id']}/versions/{row['id']}/file",
        "points_url": f"/api/route-deliveries/{row['batch_id']}/versions/{row['id']}/points",
    }


def _read_module_records(db: sqlite3.Connection, module: str) -> list[dict[str, Any]]:
    row = db.execute("SELECT records FROM modules WHERE name=?", (module,)).fetchone()
    return json.loads(row[0]) if row else []


def _write_module_records(db: sqlite3.Connection, module: str,
                          records: list[dict[str, Any]]) -> None:
    db.execute(
        "UPDATE modules SET records=? WHERE name=?",
        (json.dumps(records, ensure_ascii=False), module),
    )


def _draft_record(db: sqlite3.Connection, draft_id: int | None) -> dict[str, Any]:
    if not draft_id:
        return {}
    return next(
        (row for row in _read_module_records(db, "migration_track")
         if int(row.get("id", -1)) == int(draft_id)),
        {},
    )


def _batch_detail(db: sqlite3.Connection, batch: sqlite3.Row) -> dict[str, Any]:
    versions = db.execute(
        "SELECT * FROM route_delivery_versions WHERE batch_id=? ORDER BY id",
        (batch["id"],),
    ).fetchall()
    events = db.execute(
        "SELECT step, detail, version_id, created_at FROM route_delivery_events"
        " WHERE batch_id=? ORDER BY id",
        (batch["id"],),
    ).fetchall()
    adopted = next(
        (row for row in versions if row["id"] == batch["adopted_version_id"]), None
    )
    pending = next(
        (row for row in versions if row["id"] == batch["pending_version_id"]), None
    )
    first = versions[0] if versions else None
    correction = next(
        (row for row in reversed(versions) if row["id"] == batch["latest_correction_id"]), None
    )
    original = next((row for row in versions if row["kind"] == "original"), None)
    draft = _draft_record(db, batch["draft_id"])
    recovery = None
    if pending is not None and pending["stage"] in {"saved", "parsed", "validated"}:
        completed = {
            "saved": "file_saved",
            "parsed": "parsed",
            "validated": "validated",
        }[pending["stage"]]
        recovery = {
            "required": True,
            "completed_step": completed,
            "next_step": "confirm_receipt",
            "can_resume": True,
            "message": "文件已保存但替换回执尚未确认，可从已完成的步骤继续。",
        }
    effective = _effective_map(db, batch)
    return {
        "batch_id": batch["id"],
        "acceptance_no": batch["acceptance_no"],
        "first_acceptance_no": batch["acceptance_no"],
        "route_code": batch["route_code"],
        "individual": batch["individual"],
        "status": batch["status"],
        "draft_id": batch["draft_id"],
        "point_count": len(effective),
        "adopted_point_count": len(_point_map(_version_points(db, batch["adopted_version_id"]))),
        "created_at": batch["created_at"],
        "updated_at": batch["updated_at"],
        "first_version": _version_summary(first) if first else None,
        "original": _version_summary(original) if original else None,
        "adopted": _version_summary(adopted) if adopted else None,
        "pending": _version_summary(pending) if pending else None,
        "correction": _version_summary(correction) if correction else None,
        "versions": [_version_summary(row) for row in versions],
        "files": [
            {
                "role": row["kind"],
                "version_id": row["id"],
                "label": row["label"],
                "filename": row["filename"],
                "sha256": row["sha256"],
                "download_url": f"/api/route-deliveries/{batch['id']}/versions/{row['id']}/file",
            }
            for row in versions
        ],
        "events": [dict(row) for row in events],
        "recovery": recovery,
        "replacement": {
            "succeeded": bool(
                adopted and batch["status"] in {DELIVERY_STATUS_REPLACED, DELIVERY_STATUS_CORRECTED}
            ),
            "adopted_version_id": batch["adopted_version_id"],
            "pending_version_id": batch["pending_version_id"],
        },
        "draft": {
            "id": batch["draft_id"],
            "status": draft.get("status"),
            "delivery_version_id": draft.get("delivery_version_id"),
            "delivery_version_label": draft.get("delivery_version_label"),
            "delivery_acceptance_no": draft.get("delivery_acceptance_no"),
            "delivery_file": draft.get("delivery_file"),
            "delivery_file_sha256": draft.get("delivery_file_sha256"),
            "delivery_point_count": draft.get("delivery_point_count"),
            "delivery_correction_no": draft.get("delivery_correction_no"),
            "delivery_download_url": draft.get("delivery_download_url"),
            "uses_adopted_version": bool(
                draft and batch["adopted_version_id"]
                and draft.get("delivery_version_id") == batch["adopted_version_id"]
            ),
            "uses_pending_version": bool(
                draft and batch["pending_version_id"]
                and draft.get("delivery_version_id") == batch["pending_version_id"]
            ),
        },
    }


def _find_batch(db: sqlite3.Connection, batch_id: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM route_delivery_batches WHERE id=?", (batch_id,)
    ).fetchone()


def _require_batch(db: sqlite3.Connection, batch_id: int) -> sqlite3.Row:
    batch = _find_batch(db, batch_id)
    if batch is None:
        raise KeyError(f"交付批次 {batch_id} 不存在")
    return batch


# ---------------------------------------------------------------------------
# 草稿
# ---------------------------------------------------------------------------
def _create_draft(db: sqlite3.Connection, values: dict[str, Any],
                  file_info: dict[str, Any]) -> int:
    records = _read_module_records(db, "migration_track")
    draft_id = max((int(row.get("id", 0)) for row in records), default=0) + 1
    draft = {
        "id": draft_id,
        "status": "已绘制",
        "pending": True,
        "abnormal": False,
        "追踪个体": values.get("individual") or values.get("route_code") or "待核对路线",
        "起点区域": values.get("start_area") or values.get("route_code") or "待核对起点",
        "途经区域": values.get("via_area") or values.get("route_code") or "待核对途经",
        "终点区域": values.get("end_area") or "",
        "迁徙距离": "",
        "记录人": values.get("recorder") or "",
        "记录时段": values.get("record_period") or "",
        "备注说明": values.get("remark") or "由路线坐标交付表建立，待按实际坐标验证采样路径",
        "delivery_route_code": values.get("route_code") or "",
        "delivery_version_id": file_info.get("version_id"),
        "delivery_version_label": file_info.get("label"),
        "delivery_acceptance_no": file_info.get("acceptance_no"),
        "delivery_file": file_info.get("stored_path"),
        "delivery_file_sha256": file_info.get("sha256"),
        "delivery_point_count": file_info.get("point_count"),
        "delivery_download_url": file_info.get("download_url"),
        "delivery_status": DELIVERY_STATUS_OPEN,
    }
    records.append(draft)
    _write_module_records(db, "migration_track", records)
    return draft_id


def _update_draft(db: sqlite3.Connection, draft_id: int | None, updates: dict[str, Any]) -> None:
    if not draft_id:
        return
    records = _read_module_records(db, "migration_track")
    changed = False
    for row in records:
        if int(row.get("id", -1)) != int(draft_id):
            continue
        row.update(updates)
        changed = True
        break
    if changed:
        _write_module_records(db, "migration_track", records)


def _adopt_draft(db: sqlite3.Connection, draft_id: int | None, version: sqlite3.Row,
                 acceptance_no: str, batch_id: int) -> None:
    _update_draft(db, draft_id, {
        "delivery_version_id": version["id"],
        "delivery_version_label": version["label"],
        "delivery_acceptance_no": acceptance_no,
        "delivery_file": version["stored_path"],
        "delivery_file_sha256": version["sha256"],
        "delivery_point_count": version["point_count"],
        "delivery_download_url": (
            f"/api/route-deliveries/{batch_id}/versions/{version['id']}/file"
        ),
        "delivery_status": DELIVERY_STATUS_REPLACED,
        "delivery_adopted_at": _now(),
    })


# ---------------------------------------------------------------------------
# 版本登记
# ---------------------------------------------------------------------------
def _acceptance_no(db: sqlite3.Connection, batch_id: int) -> str:
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"SL-{day}-{batch_id:04d}"


def _insert_version(
    db: sqlite3.Connection,
    batch_id: int,
    filename: str,
    stored_path: str,
    digest: str,
    size: int,
    label: str,
    kind: str,
) -> tuple[sqlite3.Row, bool]:
    """登记版本；同一批次相同内容只登记一次。返回 (版本, 是否新建)。"""
    existing = db.execute(
        "SELECT * FROM route_delivery_versions WHERE batch_id=? AND sha256=?",
        (batch_id, digest),
    ).fetchone()
    if existing is not None:
        return existing, False
    cursor = db.execute(
        "INSERT INTO route_delivery_versions"
        "(batch_id, label, kind, filename, stored_path, sha256, size, stage, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (batch_id, label, kind, filename, stored_path, digest, size, "saved", _now()),
    )
    row = db.execute(
        "SELECT * FROM route_delivery_versions WHERE id=?", (cursor.lastrowid,)
    ).fetchone()
    _event(db, batch_id, row["id"], "file_saved", f"{digest} {filename}")
    return row, True


def _fill_points(db: sqlite3.Connection, version_id: int,
                 points: list[dict[str, str]]) -> int:
    for point in points:
        db.execute(
            "INSERT OR IGNORE INTO route_delivery_points"
            "(version_id, device_no, point_no, longitude, latitude, sample_range, remark,"
            " raw_longitude, raw_latitude) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                version_id,
                point["device_no"],
                point["point_no"],
                point["longitude"],
                point["latitude"],
                point["sample_range"],
                point.get("remark", ""),
                point.get("raw_longitude", ""),
                point.get("raw_latitude", ""),
            ),
        )
    count = db.execute(
        "SELECT COUNT(*) FROM route_delivery_points WHERE version_id=?", (version_id,)
    ).fetchone()[0]
    legacy = db.execute(
        "SELECT COUNT(*) FROM route_delivery_points WHERE version_id=? AND"
        " (substr(raw_longitude,1,1) IN ('''', '’') OR substr(raw_latitude,1,1) IN ('''', '’'))",
        (version_id,),
    ).fetchone()[0]
    db.execute(
        "UPDATE route_delivery_versions SET point_count=?, legacy_quoted=? WHERE id=?",
        (count, 1 if legacy else 0, version_id),
    )
    return count


# ---------------------------------------------------------------------------
# 对外操作
# ---------------------------------------------------------------------------
def create_batch(
    *,
    route_code: str,
    individual: str = "",
    start_area: str = "",
    via_area: str = "",
    end_area: str = "",
    recorder: str = "",
    record_period: str = "",
    remark: str = "",
    filename: str,
    data: bytes,
    label: str = "原表",
) -> dict[str, Any]:
    """受理原格式交付表并建立待验证路线草稿。"""
    route_code = str(route_code or "").strip()
    if not route_code:
        raise DeliveryError("缺少路线编号，无法建立路线草稿")
    points = parse_delivery(data)
    digest = hashlib.sha256(data).hexdigest()
    values = {
        "route_code": route_code,
        "individual": individual,
        "start_area": start_area,
        "via_area": via_area,
        "end_area": end_area,
        "recorder": recorder,
        "record_period": record_period,
        "remark": remark,
    }
    with _transaction() as db:
        duplicate = db.execute(
            "SELECT b.* FROM route_delivery_batches b"
            " JOIN route_delivery_versions v ON v.batch_id=b.id"
            " WHERE b.route_code=? AND v.sha256=? AND v.kind='original'",
            (route_code, digest),
        ).fetchone()
        if duplicate is not None:
            detail = _batch_detail(db, duplicate)
            detail["duplicate"] = True
            detail["message"] = "同一路线已受理过等值交付表，未重复登记"
            return detail
        cursor = db.execute(
            "INSERT INTO route_delivery_batches"
            "(acceptance_no, route_code, individual, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            ("", route_code, individual, DELIVERY_STATUS_OPEN, _now(), _now()),
        )
        batch_id = int(cursor.lastrowid)
        acceptance_no = _acceptance_no(db, batch_id)
        db.execute(
            "UPDATE route_delivery_batches SET acceptance_no=? WHERE id=?",
            (acceptance_no, batch_id),
        )
        stored_path, saved_digest, size = _store_bytes(batch_id, filename, data)
        version, _created = _insert_version(
            db, batch_id, _safe_name(filename), stored_path, saved_digest, size, label, "original"
        )
        _fill_points(db, version["id"], points)
        db.execute(
            "UPDATE route_delivery_versions SET stage='adopted', adopted_at=? WHERE id=?",
            (_now(), version["id"]),
        )
        db.execute(
            "UPDATE route_delivery_batches SET adopted_version_id=?, updated_at=?"
            " WHERE id=?",
            (version["id"], _now(), batch_id),
        )
        version = db.execute(
            "SELECT * FROM route_delivery_versions WHERE id=?", (version["id"],)
        ).fetchone()
        info = {
            "version_id": version["id"],
            "label": version["label"],
            "stored_path": stored_path,
            "sha256": saved_digest,
            "point_count": version["point_count"],
            "acceptance_no": acceptance_no,
            "download_url": f"/api/route-deliveries/{batch_id}/versions/{version['id']}/file",
        }
        draft_id = _create_draft(db, values, info)
        db.execute(
            "UPDATE route_delivery_batches SET draft_id=? WHERE id=?", (draft_id, batch_id)
        )
        _event(db, batch_id, version["id"], "batch_created", f"draft={draft_id}")
        detail = _batch_detail(db, _require_batch(db, batch_id))
        detail["duplicate"] = False
        detail["message"] = f"已受理路线坐标交付表，首次受理号 {acceptance_no}"
        return detail


def upload_version(
    batch_id: int,
    *,
    filename: str,
    data: bytes,
    label: str = "",
    kind: str = "auto",
    request: Any = None,
) -> dict[str, Any]:
    """保存新版本文件并登记。保存、解析、校验和确认分别落步骤，便于中断恢复。"""
    with _transaction() as db:
        _require_batch(db, batch_id)
        stored_path, digest, size = _store_bytes(batch_id, filename, data)
        existing = db.execute(
            "SELECT * FROM route_delivery_versions WHERE batch_id=? AND sha256=?",
            (batch_id, digest),
        ).fetchone()
        if existing is not None and existing["stage"] != "saved":
            return {
                "ok": True,
                "duplicate": True,
                "message": "该版本已登记，未重复增加测点数",
                "batch_id": batch_id,
                "version": _version_summary(existing),
                "detail": _batch_detail(db, _require_batch(db, batch_id)),
            }
        version, _created = _insert_version(
            db,
            batch_id,
            _safe_name(filename),
            stored_path,
            digest,
            size,
            label or f"版本 {digest[:8]}",
            kind if kind in {"replacement", "correction"} else "replacement",
        )
        db.execute(
            "UPDATE route_delivery_batches SET pending_version_id=?, status=?, updated_at=?"
            " WHERE id=?",
            (version["id"], DELIVERY_STATUS_PENDING, _now(), batch_id),
        )
    # 到这里文件已经原子落盘，版本行也已提交。此时若进程被终止，
    # 归档详情能看到 file_saved 这个实际完成的步骤。
    if request is not None:
        _maybe_crash(request)
    return _parse_and_classify(batch_id, version["id"])


def _parse_and_classify(batch_id: int, version_id: int) -> dict[str, Any]:
    with _transaction() as db:
        batch = _require_batch(db, batch_id)
        version = db.execute(
            "SELECT * FROM route_delivery_versions WHERE id=?", (version_id,)
        ).fetchone()
        if version is None:
            raise KeyError(f"版本 {version_id} 不存在")
        if version["stage"] != "saved":
            detail = _batch_detail(db, batch)
            return {
                "ok": version["stage"] not in {"rejected", "needs_correction"},
                "duplicate": version["stage"] in {"duplicate", "superseded"},
                "message": "该版本已处理，可直接确认替换回执",
                "batch_id": batch_id,
                "version": _version_summary(version),
                "detail": detail,
            }
        try:
            points = parse_delivery(_read_bytes(version["stored_path"]))
            _fill_points(db, version_id, points)
            db.execute(
                "UPDATE route_delivery_versions SET stage='parsed', error=NULL WHERE id=?",
                (version_id,),
            )
            _event(db, batch_id, version_id, "parsed", f"{len(points)} 个采样点")
        except (DeliveryError, OSError) as exc:
            message = str(exc) if isinstance(exc, DeliveryError) else "交付表文件无法读取"
            db.execute(
                "UPDATE route_delivery_versions SET stage='rejected', error=? WHERE id=?",
                (message, version_id),
            )
            db.execute(
                "UPDATE route_delivery_batches SET pending_version_id=NULL,"
                " status=?, updated_at=? WHERE id=?",
                (
                    DELIVERY_STATUS_REPLACED
                    if batch["adopted_version_id"] else DELIVERY_STATUS_OPEN,
                    _now(),
                    batch_id,
                ),
            )
            _event(db, batch_id, version_id, "rejected", message)
            detail = _batch_detail(db, _require_batch(db, batch_id))
            return {
                "ok": False,
                "duplicate": False,
                "message": f"交付表校验未通过：{message}",
                "errors": [message],
                "batch_id": batch_id,
                "detail": detail,
            }

        new_map = _point_map(points)
        old_map = _effective_map(db, batch)
        comparison = _compare_maps(old_map, new_map)
        validation_error = None
        if comparison["missing"]:
            examples = "、".join(
                f"{item['device_no']}/{item['point_no']}" for item in comparison["missing"][:5]
            )
            foreign = any(item["foreign_device_same_point"] for item in comparison["missing"])
            hint = "；另一设备的同名点不能用于补缺行" if foreign else ""
            validation_error = f"缺少同一设备和采样范围的采样点：{examples}{hint}"
        elif comparison["range_changed"]:
            examples = "、".join(
                f"{item['device_no']}/{item['point_no']}"
                for item in comparison["range_changed"][:5]
            )
            validation_error = f"采样点采样范围与已采用版本不一致：{examples}"
        if validation_error:
            db.execute(
                "UPDATE route_delivery_versions SET stage='rejected', error=? WHERE id=?",
                (validation_error, version_id),
            )
            db.execute(
                "UPDATE route_delivery_batches SET pending_version_id=NULL, status=?,"
                " updated_at=? WHERE id=?",
                (
                    DELIVERY_STATUS_REPLACED
                    if batch["adopted_version_id"] else DELIVERY_STATUS_OPEN,
                    _now(),
                    batch_id,
                ),
            )
            _event(db, batch_id, version_id, "rejected", validation_error)
            detail = _batch_detail(db, _require_batch(db, batch_id))
            return {
                "ok": False,
                "duplicate": False,
                "message": validation_error,
                "comparison": comparison,
                "batch_id": batch_id,
                "detail": detail,
            }

        db.execute(
            "UPDATE route_delivery_versions SET stage='validated', error=NULL WHERE id=?",
            (version_id,),
        )
        _event(db, batch_id, version_id, "validated", "设备号、点号、坐标与采样范围核对通过")

        if comparison["equivalent"]:
            version = db.execute(
                "SELECT * FROM route_delivery_versions WHERE id=?", (version_id,)
            ).fetchone()
            if version["kind"] == "correction":
                db.execute(
                    "UPDATE route_delivery_versions SET stage='duplicate', error=? WHERE id=?",
                    ("与当前有效坐标一致，无需更正", version_id),
                )
                db.execute(
                    "UPDATE route_delivery_batches SET pending_version_id=NULL,"
                    " updated_at=? WHERE id=?",
                    (_now(), batch_id),
                )
                _event(db, batch_id, version_id, "duplicate", "坐标未改变")
                return {
                    "ok": False,
                    "duplicate": True,
                    "message": "该文件与当前有效坐标一致，未登记新的更正凭据",
                    "comparison": comparison,
                    "batch_id": batch_id,
                    "detail": _batch_detail(db, _require_batch(db, batch_id)),
                }
            db.execute(
                "UPDATE route_delivery_versions SET kind='replacement' WHERE id=?",
                (version_id,),
            )
            detail = _batch_detail(db, _require_batch(db, batch_id))
            return {
                "ok": True,
                "duplicate": False,
                "message": "修复版与原表坐标一致，等待确认替换回执",
                "comparison": comparison,
                "batch_id": batch_id,
                "version": _version_summary(
                    db.execute("SELECT * FROM route_delivery_versions WHERE id=?",
                               (version_id,)).fetchone()
                ),
                "detail": detail,
            }

        # 坐标值确实发生变化，不能悄悄替换交付凭据。
        if version["kind"] == "correction":
            return _register_correction_locked(db, batch, version, points, comparison)
        db.execute(
            "UPDATE route_delivery_versions SET stage='needs_correction', error=? WHERE id=?",
            ("有效坐标已改变，需按更正流程另行提交", version_id),
        )
        _event(db, batch_id, version_id, "needs_correction", "有效坐标发生变化")
        detail = _batch_detail(db, _require_batch(db, batch_id))
        return {
            "ok": False,
            "duplicate": False,
            "needs_correction": True,
            "message": "该文件的设备号、点号或有效坐标发生变化，不能作为等值替换；请通过更正接口提交。",
            "comparison": comparison,
            "batch_id": batch_id,
            "detail": detail,
        }


def _register_correction_locked(
    db: sqlite3.Connection,
    batch: sqlite3.Row,
    version: sqlite3.Row,
    points: list[dict[str, str]],
    comparison: dict[str, Any],
) -> dict[str, Any]:
    correction_index = db.execute(
        "SELECT COUNT(*) FROM route_delivery_versions WHERE batch_id=? AND kind='correction'",
        (batch["id"],),
    ).fetchone()[0]
    correction_no = f"{batch['acceptance_no']}-C{correction_index}"
    db.execute(
        "UPDATE route_delivery_versions SET kind='correction', stage='correction',"
        " correction_no=?, error=NULL WHERE id=?",
        (correction_no, version["id"]),
    )
    db.execute(
        "UPDATE route_delivery_batches SET latest_correction_id=?, pending_version_id=NULL,"
        " status=?, updated_at=? WHERE id=?",
        (version["id"], DELIVERY_STATUS_CORRECTED, _now(), batch["id"]),
    )
    _event(db, batch["id"], version["id"], "correction_registered", correction_no)
    version = db.execute(
        "SELECT * FROM route_delivery_versions WHERE id=?", (version["id"],)
    ).fetchone()
    effective = _effective_map(db, _require_batch(db, batch["id"]))
    _update_draft(db, batch["draft_id"], {
        "delivery_correction_no": correction_no,
        "delivery_correction_version_id": version["id"],
        "delivery_point_count": sum(1 for _ in effective),
        "delivery_status": DELIVERY_STATUS_CORRECTED,
    })
    detail = _batch_detail(db, _require_batch(db, batch["id"]))
    return {
        "ok": True,
        "duplicate": False,
        "registered": "correction",
        "message": f"有效坐标发生变化，已登记为更正凭据 {correction_no}",
        "correction_no": correction_no,
        "comparison": comparison,
        "batch_id": batch["id"],
        "version": _version_summary(version),
        "detail": detail,
    }


def submit_correction(
    batch_id: int,
    *,
    filename: str,
    data: bytes,
    label: str = "",
    request: Any = None,
) -> dict[str, Any]:
    """另行提交真正改变有效坐标的文件。

    如果同一文件此前作为「等值替换」被拦下（needs_correction），
    从更正入口再次提交时应当转为更正凭据，而不是当作重复忽略。
    """
    points = parse_delivery(data)
    with _transaction() as db:
        batch = _require_batch(db, batch_id)
        stored_path, digest, size = _store_bytes(batch_id, filename, data)
        existing = db.execute(
            "SELECT * FROM route_delivery_versions WHERE batch_id=? AND sha256=?",
            (batch_id, digest),
        ).fetchone()
        resumable = existing is not None and existing["stage"] == "needs_correction"
        if existing is not None and not resumable:
            if existing["stage"] == "correction":
                message = "该更正文件已登记，未重复增加测点数"
            elif existing["stage"] == "saved":
                message = "该更正文件已保存，等待继续处理"
            else:
                message = "该文件的坐标与当前有效坐标一致，无需更正"
            return {
                "ok": existing["stage"] in {"correction", "saved"},
                "duplicate": True,
                "message": message,
                "batch_id": batch_id,
                "version": _version_summary(existing),
                "detail": _batch_detail(db, batch),
            }
        if resumable and existing["stage"] == "needs_correction":
            db.execute(
                "UPDATE route_delivery_versions SET kind='correction', label=?, error=NULL"
                " WHERE id=?",
                (label or existing["label"], existing["id"]),
            )
            version_id = existing["id"]
        elif existing is not None and existing["stage"] == "saved":
            version_id = existing["id"]
        else:
            version, _ = _insert_version(
                db, batch_id, _safe_name(filename), stored_path, digest, size,
                label or f"更正 {digest[:8]}", "correction",
            )
            version_id = version["id"]
        db.execute(
            "UPDATE route_delivery_batches SET pending_version_id=?, status=?, updated_at=?"
            " WHERE id=?",
            (version_id, DELIVERY_STATUS_PENDING, _now(), batch_id),
        )
    if request is not None:
        _maybe_crash(request)
    with _transaction() as db:
        batch = _require_batch(db, batch_id)
        version = db.execute(
            "SELECT * FROM route_delivery_versions WHERE id=?", (version_id,)
        ).fetchone()
        already = db.execute(
            "SELECT COUNT(*) FROM route_delivery_points WHERE version_id=?", (version_id,)
        ).fetchone()[0]
        if version["stage"] not in {"saved", "needs_correction"} and already:
            return {
                "ok": version["stage"] == "correction",
                "duplicate": True,
                "message": "该更正文件已处理",
                "batch_id": batch_id,
                "version": _version_summary(version),
                "detail": _batch_detail(db, batch),
            }
        try:
            parsed = points
            if not parsed:
                raise DeliveryError("更正文件没有采样点")
        except DeliveryError as exc:
            db.execute(
                "UPDATE route_delivery_versions SET stage='rejected', error=? WHERE id=?",
                (str(exc), version_id),
            )
            _event(db, batch_id, version_id, "rejected", str(exc))
            return {
                "ok": False,
                "message": str(exc),
                "batch_id": batch_id,
                "detail": _batch_detail(db, _require_batch(db, batch_id)),
            }
        _fill_points(db, version_id, parsed)
        db.execute(
            "UPDATE route_delivery_versions SET stage='parsed' WHERE id=?",
            (version_id,),
        )
        _event(db, batch_id, version_id, "parsed", f"{len(parsed)} 个采样点")
        comparison = _compare_maps(_effective_map(db, batch), _point_map(parsed))
        key_error = None
        if comparison["missing"] or comparison["extra"]:
            parts = []
            if comparison["missing"]:
                parts.append(
                    "缺少：" + "、".join(
                        f"{item['device_no']}/{item['point_no']}"
                        for item in comparison["missing"][:5]
                    )
                )
            if comparison["extra"]:
                parts.append(
                    "多出：" + "、".join(
                        f"{item['device_no']}/{item['point_no']}"
                        for item in comparison["extra"][:5]
                    )
                )
            key_error = "更正必须保持本组设备号和点号不变（" + "；".join(parts) + "）"
        elif comparison["range_changed"]:
            key_error = "更正必须保持采样范围不变"
        if key_error:
            db.execute(
                "UPDATE route_delivery_versions SET stage='rejected', error=? WHERE id=?",
                (key_error, version_id),
            )
            db.execute(
                "UPDATE route_delivery_batches SET pending_version_id=NULL, status=?,"
                " updated_at=? WHERE id=?",
                (
                    DELIVERY_STATUS_CORRECTED
                    if batch["latest_correction_id"] else DELIVERY_STATUS_REPLACED,
                    _now(),
                    batch_id,
                ),
            )
            _event(db, batch_id, version_id, "rejected", key_error)
            return {
                "ok": False,
                "message": key_error,
                "comparison": comparison,
                "batch_id": batch_id,
                "detail": _batch_detail(db, _require_batch(db, batch_id)),
            }
        if comparison["equivalent"]:
            db.execute(
                "UPDATE route_delivery_versions SET stage='duplicate', error=? WHERE id=?",
                ("与当前有效坐标一致，无需更正", version_id),
            )
            db.execute(
                "UPDATE route_delivery_batches SET pending_version_id=NULL, updated_at=?"
                " WHERE id=?",
                (_now(), batch_id),
            )
            _event(db, batch_id, version_id, "duplicate", "坐标未改变")
            return {
                "ok": False,
                "duplicate": True,
                "message": "该文件与当前有效坐标一致，未登记新的更正凭据",
                "comparison": comparison,
                "batch_id": batch_id,
                "detail": _batch_detail(db, _require_batch(db, batch_id)),
            }
        db.execute(
            "UPDATE route_delivery_versions SET stage='validated' WHERE id=?",
            (version_id,),
        )
        _event(db, batch_id, version_id, "validated", "更正坐标核对通过")
        version = db.execute(
            "SELECT * FROM route_delivery_versions WHERE id=?", (version_id,)
        ).fetchone()
        return _register_correction_locked(db, batch, version, parsed, comparison)


def confirm_replacement(
    batch_id: int, version_id: int | None = None, *, request: Any = None
) -> dict[str, Any]:
    """确认替换回执；幂等，并可在中断后从已保存的文件继续。"""
    with _transaction() as db:
        batch = _require_batch(db, batch_id)
        target_id = version_id or batch["pending_version_id"] or batch["adopted_version_id"]
        if target_id is None:
            raise KeyError("该批次没有可确认的版本")
        version = db.execute(
            "SELECT * FROM route_delivery_versions WHERE id=? AND batch_id=?",
            (target_id, batch_id),
        ).fetchone()
        if version is None:
            raise KeyError(f"版本 {target_id} 不属于该批次")
    if version["stage"] == "saved":
        # 进程可能在上次保存后中断；先补做解析与校验，再确认回执。
        resumed = _parse_and_classify(batch_id, version["id"])
        if not resumed.get("ok") or resumed.get("registered") == "correction":
            resumed["resumed"] = True
            return resumed
        with _transaction() as db:
            version = db.execute(
                "SELECT * FROM route_delivery_versions WHERE id=?", (target_id,)
            ).fetchone()
    if version["stage"] in {"rejected", "needs_correction", "duplicate", "superseded"}:
        reasons = {
            "rejected": f"该版本校验未通过，不能确认替换：{version['error'] or '未知原因'}",
            "needs_correction": "该文件改变了有效坐标，请另行提交更正凭据。",
            "duplicate": "该文件与当前有效坐标一致，无需替换。",
            "superseded": "该版本已被后续版本替代。",
        }
        return {
            "ok": False,
            "needs_correction": version["stage"] == "needs_correction",
            "message": reasons[version["stage"]],
            "batch_id": batch_id,
            "version": _version_summary(version),
            "detail": _batch_detail(db, _require_batch(db, batch_id)),
        }
    with _transaction() as db:
        batch = _require_batch(db, batch_id)
        version = db.execute(
            "SELECT * FROM route_delivery_versions WHERE id=?", (target_id,)
        ).fetchone()
        if batch["adopted_version_id"] == version["id"] and batch["pending_version_id"] is None:
            detail = _batch_detail(db, batch)
            return {
                "ok": True,
                "duplicate": True,
                "message": "该版本已是当前采用的交付凭据",
                "batch_id": batch_id,
                "version": _version_summary(version),
                "adopted_file": version["stored_path"],
                "download_url": f"/api/route-deliveries/{batch_id}/versions/{version['id']}/file",
                "detail": detail,
            }
        _event(db, batch_id, version["id"], "confirm_receipt", "确认替换回执")
        db.execute(
            "UPDATE route_delivery_versions SET stage='adopted', adopted_at=? WHERE id=?",
            (_now(), version["id"]),
        )
        if batch["adopted_version_id"] and batch["adopted_version_id"] != version["id"]:
            db.execute(
                "UPDATE route_delivery_versions SET stage='superseded' WHERE id=?",
                (batch["adopted_version_id"],),
            )
        db.execute(
            "UPDATE route_delivery_batches SET adopted_version_id=?, pending_version_id=NULL,"
            " status=?, updated_at=? WHERE id=?",
            (version["id"], DELIVERY_STATUS_REPLACED, _now(), batch_id),
        )
        _adopt_draft(db, batch["draft_id"], version, batch["acceptance_no"], batch_id)
        _event(db, batch_id, version["id"], "draft_updated",
               f"draft={batch['draft_id']} version={version['id']}")
        detail = _batch_detail(db, _require_batch(db, batch_id))
        return {
            "ok": True,
            "duplicate": False,
            "message": "替换回执已确认，路线草稿已改用该交付凭据",
            "batch_id": batch_id,
            "version": _version_summary(version),
            "adopted_file": version["stored_path"],
            "download_url": f"/api/route-deliveries/{batch_id}/versions/{version['id']}/file",
            "detail": detail,
        }


def resume_batch(batch_id: int, *, request: Any = None) -> dict[str, Any]:
    """从实际完成的步骤恢复：只补做尚未完成的那一步。"""
    with _transaction() as db:
        batch = _require_batch(db, batch_id)
        pending_id = batch["pending_version_id"]
        pending = None
        if pending_id:
            pending = db.execute(
                "SELECT * FROM route_delivery_versions WHERE id=?", (pending_id,)
            ).fetchone()
        detail = _batch_detail(db, batch)
    if pending is not None and pending["stage"] == "saved":
        result = _parse_and_classify(batch_id, pending["id"])
        result["resumed"] = True
        return result
    if pending is not None and pending["stage"] in {"parsed", "validated"}:
        return {
            "ok": True,
            "resumed": True,
            "message": "文件已解析校验，等待确认替换回执",
            "batch_id": batch_id,
            "detail": detail,
        }
    if detail.get("recovery"):
        return {
            "ok": True,
            "resumed": False,
            "message": detail["recovery"]["message"],
            "batch_id": batch_id,
            "detail": detail,
        }
    return {
        "ok": True,
        "resumed": False,
        "message": "没有需要恢复的中间步骤",
        "batch_id": batch_id,
        "detail": detail,
    }


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------
def list_batches(draft_id: int | None = None) -> list[dict[str, Any]]:
    with closing(_connect()) as db:
        if draft_id is not None:
            rows = db.execute(
                "SELECT * FROM route_delivery_batches WHERE draft_id=? ORDER BY id DESC",
                (draft_id,),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM route_delivery_batches ORDER BY id DESC"
            ).fetchall()
        return [_batch_detail(db, row) for row in rows]


def get_batch(batch_id: int) -> dict[str, Any] | None:
    with closing(_connect()) as db:
        batch = _find_batch(db, batch_id)
        return _batch_detail(db, batch) if batch else None


def get_batch_by_draft(draft_id: int) -> dict[str, Any] | None:
    with closing(_connect()) as db:
        batch = db.execute(
            "SELECT * FROM route_delivery_batches WHERE draft_id=? ORDER BY id DESC",
            (draft_id,),
        ).fetchone()
        return _batch_detail(db, batch) if batch else None


def get_version(batch_id: int, version_id: int) -> dict[str, Any] | None:
    with closing(_connect()) as db:
        row = db.execute(
            "SELECT * FROM route_delivery_versions WHERE id=? AND batch_id=?",
            (version_id, batch_id),
        ).fetchone()
        return _version_summary(row) if row else None


def get_version_file(batch_id: int, version_id: int) -> tuple[str, str] | None:
    with closing(_connect()) as db:
        row = db.execute(
            "SELECT stored_path, filename FROM route_delivery_versions"
            " WHERE id=? AND batch_id=?",
            (version_id, batch_id),
        ).fetchone()
        return (row["stored_path"], row["filename"]) if row else None


def get_version_points(batch_id: int, version_id: int) -> dict[str, Any] | None:
    with closing(_connect()) as db:
        version = db.execute(
            "SELECT * FROM route_delivery_versions WHERE id=? AND batch_id=?",
            (version_id, batch_id),
        ).fetchone()
        if version is None:
            return None
        points = _version_points(db, version_id)
        return {
            "version": _version_summary(version),
            "points": points,
            "legacy_quoted_points": sum(1 for point in points if point["legacy_quoted"]),
        }


def compare_versions(batch_id: int, left_id: int | None = None,
                     right_id: int | None = None) -> dict[str, Any] | None:
    with closing(_connect()) as db:
        batch = _find_batch(db, batch_id)
        if batch is None:
            return None
        left = left_id or batch["adopted_version_id"]
        right = right_id or batch["pending_version_id"]
        if right is None:
            latest = db.execute(
                "SELECT id FROM route_delivery_versions WHERE batch_id=?"
                " ORDER BY id DESC LIMIT 1",
                (batch_id,),
            ).fetchone()
            right = latest["id"] if latest else None
        if left is None or right is None:
            return {
                "batch_id": batch_id,
                "left_version_id": left,
                "right_version_id": right,
                "equivalent": False,
                "message": "缺少可对比的版本",
            }
        result = _compare_versions(db, left, right)
        result["batch_id"] = batch_id
        left_row = db.execute(
            "SELECT label FROM route_delivery_versions WHERE id=?", (left,)
        ).fetchone()
        right_row = db.execute(
            "SELECT label FROM route_delivery_versions WHERE id=?", (right,)
        ).fetchone()
        result["left_label"] = left_row["label"] if left_row else ""
        result["right_label"] = right_row["label"] if right_row else ""
        result["device_nos"] = sorted(
            {item["device_no"] for item in _version_points(db, left)}
            | {item["device_no"] for item in _version_points(db, right)}
        )
        return result


def adopt_summary(batch_id: int) -> dict[str, Any] | None:
    with closing(_connect()) as db:
        batch = _find_batch(db, batch_id)
        if batch is None:
            return None
        version = db.execute(
            "SELECT * FROM route_delivery_versions WHERE id=?",
            (batch["adopted_version_id"],),
        ).fetchone()
        return {
            "batch_id": batch_id,
            "acceptance_no": batch["acceptance_no"],
            "adopted": _version_summary(version) if version else None,
            "point_count": len(_effective_map(db, batch)),
            "download_url": (
                f"/api/route-deliveries/{batch_id}/versions/{version['id']}/file"
                if version else None
            ),
        }
