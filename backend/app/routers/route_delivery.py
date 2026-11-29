"""路线坐标交付接口：受理、版本上传、对比、确认替换、恢复、归档和更正。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from app.services import route_delivery

router = APIRouter(prefix="/api/route-deliveries", tags=["路线坐标交付"])


def _not_found(message: str) -> HTTPException:
    return HTTPException(status_code=404, detail=message)


def _bad(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=message)


async def _read_upload(upload: UploadFile | None) -> tuple[str, bytes]:
    if upload is None:
        raise _bad("缺少交付表文件")
    data = await upload.read()
    if not data:
        raise _bad("交付表文件为空")
    return upload.filename or "delivery.csv", data


@router.get("")
def list_deliveries(draft_id: int | None = None) -> dict[str, Any]:
    items = route_delivery.list_batches(draft_id=draft_id)
    return {"items": items, "total": len(items)}


@router.post("")
async def create_delivery(
    route_code: str = Form(...),
    individual: str = Form(default=""),
    start_area: str = Form(default=""),
    via_area: str = Form(default=""),
    end_area: str = Form(default=""),
    recorder: str = Form(default=""),
    record_period: str = Form(default=""),
    remark: str = Form(default=""),
    label: str = Form(default="原表"),
    file: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    filename, data = await _read_upload(file)
    try:
        return route_delivery.create_batch(
            route_code=route_code,
            individual=individual,
            start_area=start_area,
            via_area=via_area,
            end_area=end_area,
            recorder=recorder,
            record_period=record_period,
            remark=remark,
            filename=filename,
            data=data,
            label=label,
        )
    except route_delivery.DeliveryError as exc:
        raise _bad(str(exc)) from None


@router.get("/by-draft/{draft_id}")
def delivery_by_draft(draft_id: int) -> dict[str, Any]:
    detail = route_delivery.get_batch_by_draft(draft_id)
    if detail is None:
        raise _not_found(f"路线草稿 {draft_id} 没有关联的坐标交付批次")
    return detail


@router.get("/{batch_id}")
def delivery_detail(batch_id: int) -> dict[str, Any]:
    detail = route_delivery.get_batch(batch_id)
    if detail is None:
        raise _not_found(f"交付批次 {batch_id} 不存在")
    return detail


@router.post("/{batch_id}/versions")
async def upload_version(
    batch_id: int,
    request: Request,
    label: str = Form(default=""),
    kind: str = Form(default="auto"),
    file: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    filename, data = await _read_upload(file)
    try:
        return route_delivery.upload_version(
            batch_id, filename=filename, data=data, label=label, kind=kind, request=request
        )
    except KeyError as exc:
        raise _not_found(str(exc)) from None
    except route_delivery.DeliveryError as exc:
        raise _bad(str(exc)) from None


@router.post("/{batch_id}/corrections")
async def upload_correction(
    batch_id: int,
    request: Request,
    label: str = Form(default=""),
    file: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    filename, data = await _read_upload(file)
    try:
        return route_delivery.submit_correction(
            batch_id, filename=filename, data=data, label=label, request=request
        )
    except KeyError as exc:
        raise _not_found(str(exc)) from None
    except route_delivery.DeliveryError as exc:
        raise _bad(str(exc)) from None


@router.post("/{batch_id}/confirm")
def confirm_replacement(
    batch_id: int,
    request: Request,
    version_id: int | None = None,
) -> dict[str, Any]:
    try:
        return route_delivery.confirm_replacement(batch_id, version_id, request=request)
    except KeyError as exc:
        raise _not_found(str(exc)) from None


@router.post("/{batch_id}/resume")
def resume(batch_id: int) -> dict[str, Any]:
    try:
        return route_delivery.resume_batch(batch_id)
    except KeyError as exc:
        raise _not_found(str(exc)) from None


@router.get("/{batch_id}/compare")
def compare(batch_id: int, left: int | None = None, right: int | None = None) -> dict[str, Any]:
    result = route_delivery.compare_versions(batch_id, left, right)
    if result is None:
        raise _not_found(f"交付批次 {batch_id} 不存在")
    return result


@router.get("/{batch_id}/adopted")
def adopted(batch_id: int) -> dict[str, Any]:
    result = route_delivery.adopt_summary(batch_id)
    if result is None:
        raise _not_found(f"交付批次 {batch_id} 不存在")
    return result


@router.get("/{batch_id}/versions/{version_id}")
def version_detail(batch_id: int, version_id: int) -> dict[str, Any]:
    result = route_delivery.get_version(batch_id, version_id)
    if result is None:
        raise _not_found(f"版本 {version_id} 不属于交付批次 {batch_id}")
    return result


@router.get("/{batch_id}/versions/{version_id}/points")
def version_points(batch_id: int, version_id: int) -> dict[str, Any]:
    result = route_delivery.get_version_points(batch_id, version_id)
    if result is None:
        raise _not_found(f"版本 {version_id} 不属于交付批次 {batch_id}")
    return result


@router.get("/{batch_id}/versions/{version_id}/file")
def version_file(batch_id: int, version_id: int) -> FileResponse:
    found = route_delivery.get_version_file(batch_id, version_id)
    if found is None:
        raise _not_found(f"版本 {version_id} 不属于交付批次 {batch_id}")
    stored_path, filename = found
    if not Path(stored_path).is_file():
        raise _not_found("交付文件已不在磁盘上")
    return FileResponse(stored_path, media_type="text/csv; charset=utf-8", filename=filename)
