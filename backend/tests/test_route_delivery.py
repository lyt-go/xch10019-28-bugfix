"""路线坐标交付与导出修复的回归测试。

覆盖：西经导出保留负号、备注公式仍按文本、原格式受理建草稿、
缺行/串设备拦截、进程在保存后中断后的恢复、替换回执幂等、
两版同时提交只登记一次、重传不增加测点数、原样导出旧格式坐标可识别、
归档详情取回两份原始文件与首次受理号、更正凭据与本组样点数。
"""
from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "workbench.sqlite3"))
    monkeypatch.setenv("WORKBENCH_DELIVERY_DIR", str(tmp_path / "files"))
    import importlib
    import sys

    # 每个用例都从干净的内存模块开始，确保 store 指向临时库文件。
    for name in [name for name in sys.modules if name == "app" or name.startswith("app.")]:
        del sys.modules[name]
    main = importlib.import_module("app.main")
    return TestClient(main.app)


def csv_bytes(rows: list[list[str]], header: list[str] | None = None) -> bytes:
    header = header or ["设备编号", "点号", "经度", "纬度", "采样范围", "备注说明"]
    import csv

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return ("﻿" + buffer.getvalue()).encode("utf-8")


# 原格式导出：负数坐标和表格公式备注都带文本保护前缀。
ORIGINAL = [
    ["DEV-01", "P1", "'-70.4000", "43.1000", "2026-09-01", "'=现场备注"],
    ["DEV-01", "P2", "'-70.4500", "43.1500", "2026-09-01", "'=现场备注"],
    ["DEV-01", "P3", "'-70.5000", "43.2000", "2026-09-01", "'=现场备注"],
]

# 修复版导出：同一批坐标，符号和小数位保留，备注仍按文本。
REPAIRED = [
    ["DEV-01", "P1", "-70.4000", "43.1000", "2026-09-01", "'=现场备注"],
    ["DEV-01", "P2", "-70.4500", "43.1500", "2026-09-01", "'=现场备注"],
    ["DEV-01", "P3", "-70.5000", "43.2000", "2026-09-01", "'=现场备注"],
]


def create(client, data: bytes = None, route_code: str = "RT-100") -> dict:
    response = client.post(
        "/api/route-deliveries",
        data={"route_code": route_code, "individual": "雪豹-07", "recorder": "资料员"},
        files={"file": ("route_original.csv", data or csv_bytes(ORIGINAL), "text/csv")},
    )
    assert response.status_code == 200, response.text
    return response.json()


def upload(client, batch_id: int, rows: list[list[str]], label: str = "修复版",
           query: str = "") -> tuple[int, dict]:
    response = client.post(
        f"/api/route-deliveries/{batch_id}/versions{query}",
        data={"label": label},
        files={"file": (f"{label}.csv", csv_bytes(rows), "text/csv")},
    )
    return response.status_code, response.json()


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------
def test_export_keeps_west_longitude_and_protects_remarks(client):
    created = client.post(
        "/api/location_record",
        json={"values": {"设备编号": "TRK-W", "经纬度": "-70.4000,43.1000",
                         "海拔高度": "1200", "备注说明": "=现场备注"}},
    )
    assert created.status_code == 200 and created.json()["ok"]
    text = client.get("/api/location_record/export").content.decode("utf-8-sig")
    lines = [line for line in text.splitlines() if "TRK-W" in line]
    assert len(lines) == 1
    line = lines[0]
    assert "'-70.4000" not in line
    assert "-70.4000,43.1000" in line
    # 备注仍是公式文本，需要 ' 前缀
    assert "'=现场备注" in line


def test_export_marks_negative_coordinates_in_single_coordinate_column(client):
    client.post(
        "/api/migration_track",
        json={"values": {"追踪个体": "个体-1", "起点区域": "A", "途经区域": "B",
                         "终点区域": "-72.3000", "迁徙距离": "-42.5000"}},
    )
    text = client.get("/api/migration_track/export").content.decode("utf-8-sig")
    assert "-72.3000" in text
    assert "'-42.5000" in text  # 非坐标字段仍按文本保护


# ---------------------------------------------------------------------------
# 受理与校验
# ---------------------------------------------------------------------------
def test_create_batch_builds_draft_and_parses_signed_coordinates(client):
    detail = create(client)
    assert detail["duplicate"] is False
    assert detail["acceptance_no"].startswith("SL-")
    assert detail["first_acceptance_no"] == detail["acceptance_no"]
    assert detail["point_count"] == 3
    points = client.get(
        f"/api/route-deliveries/{detail['batch_id']}/versions/"
        f"{detail['original']['version_id']}/points"
    ).json()
    # 原表是旧格式导出，坐标带文本保护前缀，但仍能识别为 -70.4000
    assert points["legacy_quoted_points"] == 3
    assert points["points"][0]["raw_longitude"] == "'-70.4000"
    assert [p["longitude"] for p in points["points"]] == [
        "-70.4000", "-70.4500", "-70.5000"]
    draft = client.get(f"/api/migration_track/{detail['draft_id']}").json()
    assert draft["delivery_acceptance_no"] == detail["acceptance_no"]
    assert draft["delivery_point_count"] == 3


def test_missing_row_is_rejected_and_foreign_device_cannot_fill_it(client):
    detail = create(client)
    batch_id = detail["batch_id"]
    repaired = [
        ["DEV-01", "P1", "-70.4000", "43.1000", "2026-09-01", "起点"],
        ["DEV-01", "P3", "-70.5000", "43.2000", "2026-09-01", "终点"],
        # 另一设备的同名点试图补 P2
        ["DEV-02", "P2", "-70.4500", "43.1500", "2026-09-01", "冒名"],
    ]
    status, body = upload(client, batch_id, repaired)
    assert status == 200
    assert body["ok"] is False
    assert "DEV-01/P2" in body["message"]
    assert "另一设备" in body["message"]
    assert body["comparison"]["missing"][0]["foreign_device_same_point"] is True
    # 未采用，仍保留原版本
    after = client.get(f"/api/route-deliveries/{batch_id}").json()
    assert after["adopted"]["label"] == "原表"
    assert after["point_count"] == 3


def test_equivalent_replacement_then_confirm(client):
    detail = create(client)
    batch_id = detail["batch_id"]
    status, body = upload(client, batch_id, REPAIRED, label="修复版")
    assert status == 200 and body["ok"] is True
    assert body["comparison"]["equivalent"] is True
    # 未确认前草稿仍是旧版本
    before = client.get(f"/api/route-deliveries/{batch_id}").json()
    assert before["replacement"]["succeeded"] is False
    assert before["draft"]["uses_pending_version"] is False

    confirmed = client.post(f"/api/route-deliveries/{batch_id}/confirm").json()
    assert confirmed["ok"] is True
    detail_after = confirmed["detail"]
    assert detail_after["replacement"]["succeeded"] is True
    assert detail_after["adopted"]["label"] == "修复版"
    assert detail_after["draft"]["uses_adopted_version"] is True
    assert detail_after["first_acceptance_no"] == detail["acceptance_no"]
    # 采用版本的文件可以立即读取
    file_response = client.get(confirmed["download_url"])
    assert file_response.status_code == 200
    assert "-70.4000" in file_response.content.decode("utf-8-sig")


# ---------------------------------------------------------------------------
# 中断与恢复
# ---------------------------------------------------------------------------
def test_crash_after_save_is_recoverable_and_idempotent(server):
    """真实起一个 uvicorn 子进程，保存文件后直接 os._exit，模拟服务中断。"""
    detail = server.post(
        "/api/route-deliveries",
        data={"route_code": "RT-100", "individual": "雪豹-07", "recorder": "资料员"},
        files={"file": ("route_original.csv", csv_bytes(ORIGINAL), "text/csv")},
    ).json()
    batch_id = detail["batch_id"]

    crashed = server.post(
        f"/api/route-deliveries/{batch_id}/versions?crash=after-save",
        data={"label": "修复版"},
        files={"file": ("repaired.csv", csv_bytes(REPAIRED), "text/csv")},
    )
    # 子进程已被直接终止，客户端收到的是连接错误或 5xx
    assert crashed is None or crashed.status_code >= 500

    server.restart()
    archived = server.get(f"/api/route-deliveries/{batch_id}").json()
    assert archived["recovery"]["required"] is True
    assert archived["recovery"]["completed_step"] == "file_saved"
    assert archived["recovery"]["next_step"] == "confirm_receipt"
    assert archived["draft"]["uses_pending_version"] is False
    assert archived["replacement"]["succeeded"] is False

    resumed = server.post(f"/api/route-deliveries/{batch_id}/resume").json()
    assert resumed["ok"] is True
    assert resumed["resumed"] is True
    assert resumed["detail"]["recovery"]["completed_step"] != "file_saved"

    first = server.post(f"/api/route-deliveries/{batch_id}/confirm").json()
    assert first["ok"] is True
    adopted_url = first["download_url"]
    again = server.post(f"/api/route-deliveries/{batch_id}/confirm").json()
    assert again["ok"] is True and again.get("duplicate") is True
    downloaded = server.get(adopted_url)
    assert downloaded.status_code == 200
    assert "-70.4000" in downloaded.content.decode("utf-8-sig")
    final = server.get(f"/api/route-deliveries/{batch_id}").json()
    assert final["first_acceptance_no"] == detail["acceptance_no"]
    assert final["draft"]["uses_adopted_version"] is True


def test_confirm_after_crash_without_explicit_resume(server):
    detail = server.post(
        "/api/route-deliveries",
        data={"route_code": "RT-101", "individual": "雪豹-08"},
        files={"file": ("route_original.csv", csv_bytes(ORIGINAL), "text/csv")},
    ).json()
    batch_id = detail["batch_id"]
    server.post(
        f"/api/route-deliveries/{batch_id}/versions?crash=after-save",
        data={"label": "修复版"},
        files={"file": ("repaired.csv", csv_bytes(REPAIRED), "text/csv")},
    )
    server.restart()
    confirmed = server.post(f"/api/route-deliveries/{batch_id}/confirm").json()
    assert confirmed["ok"] is True
    assert confirmed["detail"]["draft"]["uses_adopted_version"] is True


# ---------------------------------------------------------------------------
# 重传与等值
# ---------------------------------------------------------------------------
def test_duplicate_uploads_do_not_add_points(client):
    detail = create(client)
    batch_id = detail["batch_id"]
    base_points = detail["point_count"]
    # 同一内容作为新版本重传，只登记一次
    _, first = upload(client, batch_id, REPAIRED, label="修复版")
    version_id = first["version"]["version_id"]
    _, second = upload(client, batch_id, REPAIRED, label="修复版")
    assert second.get("duplicate") is True
    assert second["version"]["version_id"] == version_id
    after = client.get(f"/api/route-deliveries/{batch_id}").json()
    assert after["point_count"] == base_points
    assert len([v for v in after["versions"] if v["kind"] == "replacement"]) == 1
    # 原表内容再提交也不会新建批次
    same = create(client)
    assert same["batch_id"] == batch_id
    assert same["duplicate"] is True


def test_two_versions_submitted_together_only_register_once(client):
    detail = create(client)
    batch_id = detail["batch_id"]
    _, first = upload(client, batch_id, REPAIRED, label="修复版A")
    _, second = upload(client, batch_id, REPAIRED, label="修复版B")
    detail_after = client.get(f"/api/route-deliveries/{batch_id}").json()
    assert len(detail_after["versions"]) == 2  # 原表 + 一份等值资料
    assert detail_after["point_count"] == 3
    assert first["ok"] and second["duplicate"] is True


# ---------------------------------------------------------------------------
# 存档旧格式
# ---------------------------------------------------------------------------
def test_legacy_quoted_export_file_is_readable(client):
    legacy_header = ["设备编号", "点号", "经纬度", "海拔高度", "备注说明", "status"]
    import csv

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(legacy_header)
    writer.writerow(["LOCA-9", "P1", "'-70.4000,43.1000", "800", "'=现场备注", "已接收"])
    legacy = ("﻿" + buffer.getvalue()).encode("utf-8")
    detail = create(client, data=legacy, route_code="RT-LEGACY")
    assert detail["point_count"] == 1
    # 旧格式被识别
    assert detail["original"]["legacy_quoted"] is True
    points = client.get(
        f"/api/route-deliveries/{detail['batch_id']}/versions/"
        f"{detail['original']['version_id']}/points"
    ).json()
    assert points["legacy_quoted_points"] == 1
    assert points["points"][0]["longitude"] == "-70.4000"
    # 原样导出文件仍可取回
    raw = client.get(
        f"/api/route-deliveries/{detail['batch_id']}/versions/"
        f"{detail['original']['version_id']}/file"
    )
    assert raw.status_code == 200
    assert b"'-70.4000,43.1000" in raw.content
    # 修复版去掉保护前缀，坐标值等值
    repaired = [["LOCA-9", "P1", "-70.4000", "43.1000", "原始导出", "=现场备注"]]
    _, body = upload(client, detail["batch_id"], repaired, label="修复版")
    assert body["ok"] is True
    assert body["comparison"]["equivalent"] is True


# ---------------------------------------------------------------------------
# 更正
# ---------------------------------------------------------------------------
def test_coordinate_change_requires_correction(client):
    detail = create(client)
    batch_id = detail["batch_id"]
    changed = [
        ["DEV-01", "P1", "-70.4000", "43.1000", "2026-09-01", "起点"],
        ["DEV-01", "P2", "-70.4500", "43.1500", "2026-09-01", "中途"],
        ["DEV-01", "P3", "-70.5000", "43.2000", "2026-09-01", "终点"],
    ]
    changed[0][2] = "-70.5000"  # 西经实际改变
    _, body = upload(client, batch_id, changed, label="改坐标版")
    assert body["needs_correction"] is True
    assert body["ok"] is False
    after = client.get(f"/api/route-deliveries/{batch_id}").json()
    assert after["adopted"]["label"] == "原表"

    correction = client.post(
        f"/api/route-deliveries/{batch_id}/corrections",
        data={"label": "更正表"},
        files={"file": ("correction.csv", csv_bytes(changed), "text/csv")},
    )
    assert correction.status_code == 200, correction.text
    payload = correction.json()
    assert payload["registered"] == "correction"
    assert payload["correction_no"].endswith("-C1")
    final = client.get(f"/api/route-deliveries/{batch_id}").json()
    assert final["point_count"] == 3
    assert final["status"] == "已更正"
    assert final["correction"]["correction_no"] == payload["correction_no"]
    assert final["first_acceptance_no"] == detail["acceptance_no"]
    # 更正后重复提交同一文件不再新增
    repeat = client.post(
        f"/api/route-deliveries/{batch_id}/corrections",
        data={"label": "更正表"},
        files={"file": ("correction.csv", csv_bytes(changed), "text/csv")},
    )
    assert repeat.json().get("duplicate") is True


def test_correction_must_keep_device_and_point_numbers(client):
    detail = create(client)
    batch_id = detail["batch_id"]
    broken = [
        ["DEV-01", "P1", "-70.5000", "43.1000", "2026-09-01", "起点"],
        ["DEV-01", "P2", "-70.4500", "43.1500", "2026-09-01", "中途"],
    ]
    response = client.post(
        f"/api/route-deliveries/{batch_id}/corrections",
        data={"label": "错误更正"},
        files={"file": ("bad.csv", csv_bytes(broken), "text/csv")},
    )
    body = response.json()
    assert body["ok"] is False
    assert "设备号和点号" in body["message"]


# ---------------------------------------------------------------------------
# 归档详情
# ---------------------------------------------------------------------------
def test_archive_detail_keeps_both_files_and_first_acceptance(client):
    detail = create(client)
    batch_id = detail["batch_id"]
    upload(client, batch_id, REPAIRED, label="修复版")
    confirm = client.post(f"/api/route-deliveries/{batch_id}/confirm").json()
    archive = client.get(f"/api/route-deliveries/{batch_id}").json()
    assert archive["first_acceptance_no"] == detail["acceptance_no"]
    assert {v["kind"] for v in archive["versions"]} == {"original", "replacement"}
    for version in archive["versions"]:
        file_response = client.get(
            f"/api/route-deliveries/{batch_id}/versions/{version['version_id']}/file"
        )
        assert file_response.status_code == 200
    # 重新进入归档详情，替换仍是成功状态
    again = client.get(f"/api/route-deliveries/{batch_id}").json()
    assert again["replacement"]["succeeded"] is True
    assert again["draft"]["uses_adopted_version"] is True
    assert again["draft"]["delivery_file_sha256"] == again["adopted"]["sha256"]
