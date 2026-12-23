"""音频能力 API 路由 — 音频页签与音频库管理的数据面（/api/audio）。

音频库本体（声纹身份/语音片段/录制单元/声纹识别）的完整管理面；
音源同步业务（目录扫描/推送接入）在实体路由 /api/entity/audiosync。
"""

from __future__ import annotations

from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Body, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel

from core.log import log
from services.audio import (
    MAX_CAPTURE_BYTES,
    AudioNotConfigured,
    AudioServiceFacade,
    CaptureError,
    ConfirmRequest,
    MarkReadRequest,
    MergeRequest,
    SegmentUpdateRequest,
    SpeakerBindRequest,
    SpeakerUpdateRequest,
)

router = APIRouter(prefix="/audio", tags=["audio"])

_audio = AudioServiceFacade()


# ── 状态总览 ─────────────────────────────────────────────────────


@router.get("/status")
async def status() -> Dict[str, Any]:
    """音频核心状态：提供者链可用性 + 语音会话配置 + 库统计 + 注入情况。"""
    return await _audio.status()


@router.get("/stats")
async def stats() -> Dict[str, Any]:
    """音频库总览统计 + 配置状态。"""
    return await _audio.stats()


@router.get("/capabilities")
async def capabilities() -> Dict[str, Any]:
    """声音能力（语音合成/音色管理/音乐生成）的提供者状态与生效优先级链。"""
    return _audio.sound_capabilities()


# ── 音色预设（AI 与 Web 共用的音色库） ─────────────────────────────


class VoicePresetRequest(BaseModel):
    id: str = ""
    name: str
    voice_id: str = ""
    reference_audio: str = ""
    reference_text: str = ""
    note: str = ""


class VoiceAssignRequest(BaseModel):
    scene: str
    preset_id: str = ""


@router.get("/voice-presets")
async def voice_presets() -> Dict[str, Any]:
    """音色预设库与场景指派（声音页·音色面板）。"""
    return _audio.voice_preset_overview()


@router.post("/voice-presets")
async def save_voice_preset(req: VoicePresetRequest) -> Dict[str, Any]:
    """新建/更新音色预设（id 空=新建）。"""
    try:
        return _audio.save_voice_preset(req.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.delete("/voice-presets/{preset_id}")
async def delete_voice_preset(preset_id: str) -> Dict[str, Any]:
    """删除未被指派的音色预设。"""
    try:
        _audio.delete_voice_preset(preset_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"success": True, "deleted": preset_id}


@router.post("/voice-presets/assign")
async def assign_voice(req: VoiceAssignRequest) -> Dict[str, Any]:
    """场景指派：default / realtime（preset_id 空=清除；realtime 空=跟随默认）。"""
    try:
        _audio.assign_voice(req.scene.strip(), req.preset_id.strip())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"success": True, "scene": req.scene, "preset_id": req.preset_id}


class AnalyzeRequest(BaseModel):
    path: str


@router.post("/analyze")
async def analyze(req: AnalyzeRequest) -> Dict[str, Any]:
    """对上传目录内的音频文件执行转写并经入库管线存档（含声纹识别）。"""
    try:
        return await _audio.analyze_file(req.path)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except AudioNotConfigured as exc:
        raise HTTPException(503, str(exc)) from exc


@router.post("/capture")
async def capture(
    request: Request, source: Literal["microphone", "shared"],
    started_ms: int = Query(default=0, ge=0), keep: bool = False,
) -> Dict[str, Any]:
    """提交 16 kHz 单声道采集帧，最长一分钟，原音留存须明确开启。"""
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/octet-stream":
        raise HTTPException(415, "需要二进制音频帧")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_CAPTURE_BYTES:
            raise HTTPException(413, "录音超过一分钟上限")
        data.extend(chunk)
    try:
        return await _audio.capture(bytes(data), source=source, started_ms=started_ms, keep=keep)
    except CaptureError as exc:
        raise HTTPException(422, str(exc)) from exc
    except AudioNotConfigured as exc:
        raise HTTPException(503, str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(504, "录音转写超时") from exc
    except Exception as exc:
        log(f"处理浏览器录音失败: {type(exc).__name__}", "ERROR", tag="音频")
        raise HTTPException(500, "处理录音失败，请检查识别服务和音频库状态") from exc


# ── 声纹身份（说话人） ────────────────────────────────────────────


@router.get("/speakers")
async def list_speakers(
    status: str = "", keyword: str = "", limit: int = 50, offset: int = 0,
) -> Dict[str, Any]:
    """说话人列表（状态/关键字过滤 + 分页）。"""
    return await _audio.list_speakers(status=status, keyword=keyword,
                                      limit=limit, offset=offset)


@router.post("/speakers/merge")
async def merge_speakers(req: MergeRequest) -> Dict[str, Any]:
    """身份合并：source_id 并入 target_id。"""
    try:
        return await _audio.merge_speakers(req.source_id, req.target_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/speakers/{speaker_id}/refine")
async def refine_speaker(speaker_id: int) -> Dict[str, Any]:
    """声纹重建：以当前样本池重立声纹锚（剔除坏样本后复位用）。"""
    try:
        return await _audio.refine_speaker(speaker_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/speakers/prune")
async def prune_speakers(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """批量剔除待确认说话人；include_with_samples=true 时连样本一并剔除。"""
    return await _audio.prune_speakers(bool(payload.get("include_with_samples", False)))


@router.get("/speakers/similarity-map")
async def speakers_similarity_map(
    status: str = "pending", neighbors: int = 3, threshold: float = 0.0,
) -> Dict[str, Any]:
    """声纹相似度分布图：聚邻排序 + 估计人数 + 相似度矩阵（热力图用）。"""
    return await _audio.similarity_map(status, neighbors, threshold)


@router.post("/speakers/consolidate")
async def consolidate_speakers(payload: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
    """相似度合并整理：质心聚类找出分裂的临时说话人 + 低价值清理。"""
    return await _audio.consolidate_speakers(payload)


@router.get("/speakers/{speaker_id}")
async def get_speaker(speaker_id: int) -> Dict[str, Any]:
    """说话人详情：档案 + 样本池 + 近期话语。"""
    detail = await _audio.speaker_detail(speaker_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="说话人不存在")
    return detail


@router.patch("/speakers/{speaker_id}")
async def update_speaker(speaker_id: int, req: SpeakerUpdateRequest) -> Dict[str, Any]:
    """编辑说话人档案（姓名/角色/状态/独立阈值/备注/设备来源）。"""
    updated = await _audio.update_speaker(speaker_id, **req.model_dump())
    if not updated:
        raise HTTPException(status_code=404, detail="说话人不存在")
    return {"speaker": updated}


@router.post("/speakers/{speaker_id}/bind")
async def bind_speaker(speaker_id: int, req: SpeakerBindRequest) -> Dict[str, Any]:
    """声纹身份 ↔ 实体画像绑定（空 scope 解绑）。"""
    try:
        updated = await _audio.bind_speaker(speaker_id, req.entity_scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="说话人不存在")
    return {"speaker": updated}


@router.get("/speakers/by-entity/{entity_scope:path}")
async def speakers_by_entity(entity_scope: str) -> Dict[str, Any]:
    """反向查询：实体画像绑定的全部声纹身份。"""
    speakers = await _audio.speakers_for_entity(entity_scope)
    return {"entity_scope": entity_scope, "speakers": speakers}


@router.post("/speakers/{speaker_id}/confirm")
async def confirm_speaker(speaker_id: int, req: ConfirmRequest) -> Dict[str, Any]:
    """确认临时说话人：赋予正式姓名并转为已确认状态。"""
    updated = await _audio.confirm_speaker(speaker_id, req.name, role=req.role)
    if not updated:
        raise HTTPException(status_code=404, detail="说话人不存在")
    return {"speaker": updated}


@router.delete("/speakers/{speaker_id}")
async def delete_speaker(speaker_id: int) -> Dict[str, Any]:
    """删除说话人（级联：样本池与全部话语片段一并删除）。"""
    deleted = await _audio.delete_speaker(speaker_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="说话人不存在")
    return {"deleted": deleted}


@router.delete("/samples/{sample_id}")
async def delete_sample(sample_id: int) -> Dict[str, Any]:
    """删除单条声纹样本（样本池清理）。"""
    if not await _audio.delete_sample(sample_id):
        raise HTTPException(status_code=404, detail="样本不存在")
    return {"deleted": sample_id}


# ── 声纹识别 ──────────────────────────────────────────────────────


@router.post("/identify/audio", form_limits={"max_files": 1, "max_fields": 2})
async def identify_audio(
    file: UploadFile = File(...),
    ingest: bool = Form(default=False),
    source_time: str = Form(default=""),
) -> Dict[str, Any]:
    """音频级识别：上传音频转写+提声纹，逐段返回候选；ingest=true 时入库。

    source_time（可选）：音频原始录制时刻（epoch 毫秒或 ISO8601），透传 ASR。
    """
    try:
        return await _audio.identify_audio(
            file.filename or "", await file.read(),
            ingest=ingest, source_time=source_time)
    except AudioNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/enroll/audio", form_limits={"max_files": 1, "max_fields": 3})
async def enroll_audio(
    file: UploadFile = File(...),
    name: str = Form(...),
    role: str = Form(default=""),
    notes: str = Form(default=""),
) -> Dict[str, Any]:
    """音频注册：上传清晰人声音频，提声纹创建正式说话人。"""
    try:
        return await _audio.enroll_audio(
            file.filename or "", await file.read(), name, role=role, notes=notes)
    except AudioNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# ── 语音片段 ──────────────────────────────────────────────────────


@router.get("/segments")
async def list_segments(
    speaker_id: Optional[int] = None,
    recording_path: str = "",
    time_from: str = "", time_to: str = "",
    q: str = "",
    unread_only: bool = False,
    limit: int = 20, offset: int = 0,
    order: str = "desc",
) -> Dict[str, Any]:
    """片段查询：q 非空走语义+全文混合检索，否则时间线（说话人/录制/时间/未读过滤）。

    order=asc 时按时间正序返回（时间线视图）。"""
    return await _audio.list_segments(
        speaker_id=speaker_id, recording_path=recording_path,
        time_from=time_from, time_to=time_to, q=q,
        unread_only=unread_only, limit=limit, offset=offset, order=order)


@router.patch("/segments/{segment_id}")
async def update_segment(segment_id: int, req: SegmentUpdateRequest) -> Dict[str, Any]:
    """编辑片段：归属改派（speaker_id，显式 null = 未知）和/或转写文本修订。"""
    if not await _audio.get_segment(segment_id):
        raise HTTPException(status_code=404, detail="片段不存在")
    fields_set = req.model_fields_set
    if "speaker_id" in fields_set and req.speaker_id is not None \
            and not await _audio.speaker_detail(req.speaker_id):
        raise HTTPException(status_code=404, detail="目标说话人不存在")
    updated = await _audio.update_segment(segment_id, req)
    return {"segment": updated}







@router.delete("/segments/{segment_id}")
async def delete_segment(segment_id: int) -> Dict[str, Any]:
    """删除语音片段。"""
    if not await _audio.delete_segment(segment_id):
        raise HTTPException(status_code=404, detail="片段不存在")
    return {"deleted": segment_id}


@router.post("/segments/mark-read")
async def mark_read(req: MarkReadRequest) -> Dict[str, Any]:
    """批量标记片段已读/未读；segment_ids 为空作用于全部。"""
    marked = await _audio.mark_read(req.segment_ids, read=req.read)
    return {"marked": marked, "read": req.read}


@router.delete("/segments")
async def delete_segments(
    speaker_id: Optional[int] = None,
    entity: str = "",
    recording_path: str = "",
    time_from: str = "",
    time_to: str = "",
    unread_only: bool = False,
) -> Dict[str, Any]:
    """按筛选批量清空片段（级联挂接的声纹样本）；无条件时清空全部片段。"""
    return await _audio.delete_segments(
        speaker_id=speaker_id, entity_scope=entity.strip(),
        recording_path=recording_path,
        time_from=time_from, time_to=time_to, unread_only=unread_only)


# ── 录制单元 ──────────────────────────────────────────────────────


@router.get("/recordings")
async def list_recordings(limit: int = 50, offset: int = 0) -> Dict[str, Any]:
    """录制单元登记清单（同步的增量依据与处理结果）。"""
    return await _audio.list_recordings(limit=limit, offset=offset)


@router.delete("/recordings")
async def delete_recording(path: str = Query(...)) -> Dict[str, Any]:
    """手动删除录制单元及其衍生资源（片段/样本级联）。"""
    if not await _audio.get_recording(path):
        raise HTTPException(status_code=404, detail="录制单元不存在")
    return {"path": path, **await _audio.delete_recording(path)}
