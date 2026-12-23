"""声纹匹配引擎与 ingest 管线测试：阈值判定/临时 ID/样本累积/身份合并/入库。"""

from __future__ import annotations

import math

import pytest

from agent.audio import matcher
from agent.audio.ingest import ingest_payload
from agent.audio.schemas import IngestPayload, SegmentIn
from agent.audio.store import AudioStore


def vec(dim: int) -> list[float]:
    return [1.0 if i == dim else 0.0 for i in range(192)]


def tilted(dim: int, cosine: float) -> list[float]:
    """构造与 vec(dim) 余弦相似度为 cosine 的向量。"""
    v = vec(dim + 1)
    v[dim] = cosine
    v[dim + 1] = math.sqrt(1 - cosine * cosine)
    return v


@pytest.fixture
async def store(tmp_path):
    s = AudioStore(str(tmp_path / "voiceprints.sqlite3"))
    yield s
    await s.close()


class TestMatchAndIdentify:
    async def test_enroll_and_match_known(self, store: AudioStore) -> None:
        s = await matcher.enroll(store, "张三", vec(0), role="家人")
        candidates = await matcher.match_vector(store, tilted(0, 0.9))
        assert candidates[0]["id"] == s["id"]
        assert candidates[0]["matched"] is True
        assert candidates[0]["similarity"] == pytest.approx(0.9, abs=1e-3)

    async def test_channel_template_scoring(self, store: AudioStore) -> None:
        """信道判据：同信道样本的加权质心参与 max 评分，补偿信道漂移。

        手机信道的重样本把锚拉离查询方向（锚判据失分），麦克风信道
        两条对称样本的质心精确落回查询方向——信道模板给出满分边际。
        """
        s = await store.create_speaker(name="张三")
        sid = int(s["id"])
        p = [0.574, 0.0, 0.819] + [0.0] * 189          # phone：偏 e2 平面
        m1 = [0.906, 0.423, 0.0] + [0.0] * 189         # mic：对称偏 e1
        m2 = [0.906, -0.423, 0.0] + [0.0] * 189
        await store.add_sample(sid, p, channel="phone", duration_ms=10000)
        await store.add_sample(sid, m1, channel="mic", duration_ms=1000)
        await store.add_sample(sid, m2, channel="mic", duration_ms=1000)

        no_channel = await matcher.match_vector(store, vec(0))
        assert no_channel[0]["matched"] is True
        assert no_channel[0]["similarity"] == pytest.approx(0.906, abs=1e-3)
        assert no_channel[0]["anchor_similarity"] < 0.75  # 锚被 phone 权重拉偏

        with_channel = await matcher.match_vector(store, vec(0), channel="mic")
        best = with_channel[0]
        assert best["channel_similarity"] == pytest.approx(1.0, abs=1e-3)
        assert best["similarity"] == pytest.approx(1.0, abs=1e-3)  # 信道判据赢得 max
        assert best["matched"] is True

    async def test_enroll_same_name_accumulates(self, store: AudioStore) -> None:
        """一人一档案：同名已确认档案直接累积样本，不重复建档。"""
        s1 = await matcher.enroll(store, "张三", vec(0))
        s2 = await matcher.enroll(store, "张三", tilted(0, 0.9))
        assert s2["id"] == s1["id"]
        assert (await store.list_speakers())["total"] == 1
        assert len(await store.list_samples(int(s1["id"]))) == 2

    async def test_enroll_alien_voice_rejected_on_accumulate(self, store: AudioStore) -> None:
        """同名累积仍过相干门：声音对不上的注册被拒入（防张冠李戴）。"""
        s1 = await matcher.enroll(store, "张三", vec(0))
        s2 = await matcher.enroll(store, "张三", vec(7))
        assert s2["sample_rejected"] is True
        assert len(await store.list_samples(int(s1["id"]))) == 1

    async def test_identify_known_accumulates(self, store: AudioStore) -> None:
        s = await matcher.enroll(store, "张三", vec(0))
        result = await matcher.identify(store, tilted(0, 0.95), audio_ms=3000)
        assert result["is_new"] is False
        assert result["speaker"]["id"] == s["id"]
        # 自动累积样本 + 命中回写
        assert len(await store.list_samples(s["id"])) == 2
        speaker = await store.get_speaker(s["id"])
        assert speaker is not None
        assert speaker["match_count"] == 1
        assert speaker["total_audio_ms"] == 3000

    async def test_identify_unknown_creates_pending(self, store: AudioStore) -> None:
        await matcher.enroll(store, "张三", vec(0))
        result = await matcher.identify(store, vec(5))
        assert result["is_new"] is True
        speaker = result["speaker"]
        assert speaker is not None
        assert speaker["status"] == "pending"
        assert speaker["speaker_key"].startswith("spk_tmp_")
        # 新人样本已入池
        assert len(await store.list_samples(speaker["id"])) == 1

    async def test_per_speaker_threshold_overrides_global(self, store: AudioStore) -> None:
        s = await matcher.enroll(store, "张三", vec(0))
        await store.update_speaker(s["id"], threshold=0.95)
        # 0.9 ≥ 全局 0.75 但 < 独立 0.95 → 判为新人
        result = await matcher.identify(store, tilted(0, 0.9))
        assert result["is_new"] is True
        candidates = result["candidates"]
        assert candidates[0]["matched"] is False
        assert candidates[0]["threshold"] == 0.95

    async def test_match_topk_candidates(self, store: AudioStore) -> None:
        await matcher.enroll(store, "张三", vec(0))
        await matcher.enroll(store, "李四", vec(1))
        candidates = await matcher.match_vector(store, tilted(0, 0.8), top_k=5)
        assert len(candidates) == 2
        assert candidates[0]["name"] == "张三"
        # 正交向量相似度为 0，李四未达标
        assert candidates[1]["matched"] is False


class TestSeparationGate:
    """AS-Norm 分离度门：候选须高出本次查询的冒充者分布才认亲。"""

    @staticmethod
    async def _enroll_four(store: AudioStore) -> None:
        for name, dim in (("张三", 0), ("李四", 1), ("王五", 2), ("赵六", 3)):
            await matcher.enroll(store, name, vec(dim))

    async def test_ambiguous_query_downgraded(self, store: AudioStore) -> None:
        """贴近阈值的漂移查询且他人也得分（模糊）→ 降级待确认，不冒险认亲。"""
        await self._enroll_four(store)
        # tilted(0,0.76) 对李四（e1 分量 0.65）也像 → cohort 抬高 → z < 2
        candidates = await matcher.match_vector(store, tilted(0, 0.76))
        assert candidates[0]["name"] == "张三"
        assert candidates[0]["similarity"] >= 0.75  # 余弦过了阈值
        assert candidates[0]["separation"] is not None
        assert candidates[0]["separation"] < 2.0
        assert candidates[0]["matched"] is False  # 分离度门拒绝

    async def test_clear_query_passes(self, store: AudioStore) -> None:
        """清晰查询（远超阈值且 cohort 低）→ 分离度足够，正常认亲。"""
        await self._enroll_four(store)
        candidates = await matcher.match_vector(store, tilted(0, 0.9))
        assert candidates[0]["name"] == "张三"
        assert candidates[0]["separation"] > 2.0
        assert candidates[0]["matched"] is True

    async def test_small_library_skips_gate(self, store: AudioStore) -> None:
        """冒充 cohort <3 人无统计意义 → 门自动不启用（纯余弦判定）。"""
        await matcher.enroll(store, "张三", vec(0))
        await matcher.enroll(store, "李四", vec(1))
        await matcher.enroll(store, "王五", vec(2))
        candidates = await matcher.match_vector(store, tilted(0, 0.76))
        assert candidates[0]["separation"] is None
        assert candidates[0]["matched"] is True

    async def test_gate_disabled_by_config(self, store: AudioStore) -> None:
        """audio_match_separation=0 → 门关闭，回到纯阈值判定。"""
        from core.config import ConfigManager
        ConfigManager.set("audio_match_separation", 0)
        try:
            await self._enroll_four(store)
            candidates = await matcher.match_vector(store, tilted(0, 0.76))
            assert candidates[0]["separation"] is None
            assert candidates[0]["matched"] is True
        finally:
            ConfigManager.set("audio_match_separation", 2.0)


class TestConfirmAndMerge:
    async def test_confirm_pending(self, store: AudioStore) -> None:
        created = await matcher.identify(store, vec(3))
        tmp = created["speaker"]
        confirmed = await matcher.confirm(store, tmp["id"], "王五", role="朋友")
        assert confirmed is not None
        assert confirmed["name"] == "王五"
        assert confirmed["status"] == "confirmed"
        assert confirmed["speaker_key"].startswith("spk_")

    async def test_merge_fuses_pool_and_segments(self, store: AudioStore) -> None:
        target = await matcher.enroll(store, "张三", vec(0))
        tmp = (await matcher.identify(store, vec(3)))["speaker"]
        seg_id = await store.add_segment(speaker_id=tmp["id"], transcript="我是张三")
        result = await matcher.merge(store, tmp["id"], target["id"])
        assert result["samples_moved"] == 1
        assert result["target"]["id"] == target["id"]
        # 源档案删除，片段重指向，样本池融合
        assert await store.get_speaker(tmp["id"]) is None
        seg = await store.get_segment(seg_id)
        assert seg is not None and seg["speaker_id"] == target["id"]
        assert len(await store.list_samples(target["id"])) == 2

    async def test_merge_same_id_rejected(self, store: AudioStore) -> None:
        s = await matcher.enroll(store, "张三", vec(0))
        with pytest.raises(ValueError):
            await matcher.merge(store, s["id"], s["id"])


class TestIngest:
    async def test_transcript_batch_preserves_order_time_and_atomicity(self, store: AudioStore) -> None:
        import sqlite3

        payload = IngestPayload(
            device_source="browser_shared", ts=500, source_file="a.wav",
            segments=[
                SegmentIn(text="开会", start_ms=500, end_ms=2600, part_start_ms=500, vector=vec(1)),
                SegmentIn(text="。"),
                SegmentIn(text="资料", abs_start_ms=11000, start_ms=2700, end_ms=3500),
            ],
        )
        db = await store._get_db()
        await db.execute("CREATE TRIGGER break_batch BEFORE INSERT ON audio_segments "
                         "WHEN new.transcript='资料' BEGIN SELECT RAISE(ABORT, 'reject'); END")
        with pytest.raises(sqlite3.IntegrityError, match="reject"):
            await ingest_payload(payload, store=store)
        assert (await store.list_segments())["total"] == 0
        await db.execute("DROP TRIGGER break_batch")
        result = await ingest_payload(payload, store=store)
        assert (result.ingested, result.skipped) == (2, 1)
        one, two = [await store.get_segment(item.segment_id) for item in result.results]
        assert one and two and one["speaker_id"] is None and two["speaker_id"] is None
        assert (one["transcript"], one["part_start_ms"], one["ts_ns"]) == ("开会", 500, 500_500_000_000)
        assert (two["transcript"], two["ts_ns"]) == ("资料", 11_000_000_000)
        assert len(await store.search_segments("开会")) == 1
        assert (await store.stats())["speakers"] == 0

    async def test_ingest_known_and_new(self, store: AudioStore) -> None:
        s = await matcher.enroll(store, "张三", vec(0))
        payload = IngestPayload(
            source_file="/nas/a.wav",
            device_source="客厅麦克风",
            ts=1_785_988_800,
            segments=[
                SegmentIn(start_ms=0, end_ms=3000, text="今天天气不错", vector=tilted(0, 0.95)),
                SegmentIn(start_ms=3000, end_ms=6000, text="你是谁", vector=vec(7)),
                SegmentIn(start_ms=6000, end_ms=7000, text="无声纹段", vector=None),
            ],
        )
        result = await ingest_payload(payload, store=store)
        assert result.ingested == 3
        known, new, no_vec = result.results
        assert known.speaker_id == s["id"] and known.is_new_speaker is False
        assert known.similarity == pytest.approx(0.95, abs=1e-3)
        assert new.is_new_speaker is True and new.speaker_key.startswith("spk_tmp_")
        # 默认挂接（audio_attach_unidentified）：无声纹段归入前一段的说话人
        assert no_vec.speaker_id == new.speaker_id
        seg_no_vec = await store.get_segment(no_vec.segment_id)
        assert seg_no_vec is not None and seg_no_vec["speaker_id"] == new.speaker_id
        # 片段落库 + 未读计数 + 说话人时长累计
        assert await store.unread_count() == 3
        speaker = await store.get_speaker(s["id"])
        assert speaker is not None and speaker["total_audio_ms"] == 3000
        segments = await store.list_segments(limit=10)
        assert segments["total"] == 3
        # 转写文本可被检索
        hits = await store.search_segments("天气")
        assert len(hits) == 1

    async def test_ingest_empty_payload(self, store: AudioStore) -> None:
        result = await ingest_payload(IngestPayload(), store=store)
        assert result.ingested == 0
        assert result.results == []

    async def test_abs_time_overrides_base_offset(self, store: AudioStore) -> None:
        """FunASR 回传的 abs_start_ms（source_time 换算）优先于 基准+偏移。"""
        abs_ms = 1_786_005_000_000  # 录制当天的绝对时刻（epoch 毫秒）
        payload = IngestPayload(
            source_file="/nas/a.wav",
            ts=1_785_988_800,  # 处理时刻（与录制时刻不同）
            segments=[
                SegmentIn(start_ms=5000, end_ms=8000, text="带绝对时间",
                          vector=vec(0), abs_start_ms=abs_ms, abs_end_ms=abs_ms + 3000),
                SegmentIn(start_ms=9000, end_ms=10000, text="旧契约", vector=vec(0)),
            ],
        )
        result = await ingest_payload(payload, store=store)
        assert result.ingested == 2
        segs = await store.list_segments(limit=10)
        by_text = {s["transcript"]: s["ts_ns"] for s in segs["items"]}
        # 绝对时间直接采用（不被处理时刻污染）
        assert by_text["带绝对时间"] == abs_ms * 1_000_000
        # 旧契约回退 基准 + 段内偏移
        assert by_text["旧契约"] == 1_785_988_800_000_000_000 + 9000 * 1_000_000


class TestIngestQualityGate:
    async def test_noise_segments_skipped(self, store: AudioStore) -> None:
        """纯标点/空白段：跳过不建档不计片段。"""
        from agent.audio.ingest import is_noise_text
        assert is_noise_text("，") and is_noise_text("。 ")
        assert is_noise_text("...?!") and is_noise_text("  ")
        assert not is_noise_text("你好") and not is_noise_text("嗯。")

        result = await ingest_payload(IngestPayload(
            source_file="/nas/a.wav",
            segments=[
                SegmentIn(start_ms=0, end_ms=500, text="，", vector=vec(0)),
                SegmentIn(start_ms=500, end_ms=3500, text="正经内容", vector=vec(0)),
            ],
        ), store=store)
        assert result.skipped == 1
        assert result.ingested == 1
        assert result.results[0].is_new_speaker is True
        speakers = await store.list_speakers()
        assert speakers["total"] == 1  # 噪音段没有建第二个说话人

    async def test_short_segments_not_enrolled(self, store: AudioStore) -> None:
        """短于 min_audio_ms 的段：不匹配不建档（防过度分裂）；
        关闭挂接配置时归属为未知。"""
        from core.config import ConfigManager
        ConfigManager.set("audio_attach_unidentified", False)
        result = await ingest_payload(IngestPayload(
            source_file="/nas/a.wav",
            segments=[
                SegmentIn(start_ms=0, end_ms=800, text="嗯", vector=vec(0)),       # 0.8s 短段
                SegmentIn(start_ms=800, end_ms=4800, text="完整的一句话内容", vector=vec(1)),
            ],
        ), store=store)
        assert result.ingested == 2
        short, normal = result.results
        assert short.speaker_id is None  # 短段未识别（挂接已关）
        assert normal.is_new_speaker is True
        speakers = await store.list_speakers()
        assert speakers["total"] == 1  # 短段没建档
        segs = await store.list_segments(limit=10)
        by_text = {s["transcript"]: s for s in segs["items"]}
        assert by_text["嗯"]["transcript"] == "嗯"  # 文本仍留存可检索
        assert by_text["嗯"]["speaker_id"] is None

    async def test_attach_unidentified_default_on(self, store: AudioStore) -> None:
        """默认挂接：短段/无声纹段归入同录制最近的已归属段（不采样不建档）。"""
        result = await ingest_payload(IngestPayload(
            source_file="/nas/a.wav", recording_path="/nas/rec1",
            segments=[
                SegmentIn(start_ms=0, end_ms=1000, text="前置短段", vector=None),  # 无向量
                SegmentIn(start_ms=1000, end_ms=5000, text="长段", vector=vec(0)),
                SegmentIn(start_ms=5000, end_ms=6000, text="对", vector=vec(1)),  # 1s 短段
            ],
        ), store=store)
        first, long_seg, short_seg = result.results
        assert long_seg.speaker_id is not None
        # 前置无向量段挂到后面最近的已归属段；短段挂到前一段
        assert first.speaker_id == long_seg.speaker_id
        assert short_seg.speaker_id == long_seg.speaker_id
        speakers = await store.list_speakers()
        assert speakers["total"] == 1  # 都没新建档
        # 挂接不采样：池中只有长段识别产生的 1 条样本
        assert len(await store.list_samples(long_seg.speaker_id)) == 1


class TestPrunePending:
    async def test_prune_only_empty_pending(self, store: AudioStore) -> None:
        """只清理无样本的临时档案；有样本的 pending 与 confirmed 保留。"""
        s1 = await store.create_speaker(status="pending")  # 无样本 → 清理
        tmp = (await matcher.identify(store, vec(0)))["speaker"]  # 有样本 → 保留
        confirmed = await matcher.enroll(store, "张三", vec(1))   # confirmed → 保留
        deleted = await store.prune_pending_speakers()
        assert [d["id"] for d in deleted] == [s1["id"]]
        assert await store.get_speaker(tmp["id"]) is not None
        assert await store.get_speaker(confirmed["id"]) is not None

    async def test_prune_all_pending_with_samples(self, store: AudioStore) -> None:
        """include_with_samples=True：级联剔除全部 pending（样本+片段一并删除），
        confirmed 保留。"""
        tmp = (await matcher.identify(store, vec(0)))["speaker"]  # pending 有样本
        seg_id = await store.add_segment(speaker_id=tmp["id"], transcript="片段")
        confirmed = await matcher.enroll(store, "张三", vec(1))
        deleted = await store.prune_pending_speakers(include_with_samples=True)
        assert [d["id"] for d in deleted] == [tmp["id"]]
        assert await store.get_speaker(tmp["id"]) is None
        assert await store.list_samples(tmp["id"]) == []
        assert await store.get_segment(seg_id) is None  # 片段级联删除
        assert await store.get_speaker(confirmed["id"]) is not None


class TestSpeakerCompare:
    async def test_compare_reports_all_criteria(self, store: AudioStore) -> None:
        """精确对比：锚对锚 + 样本最佳配对 + 同信道模板交叉 + 合并判读。"""
        a = await matcher.enroll(store, "张三", vec(0), channel="mic")
        b = await matcher.enroll(store, "张三分身", tilted(0, 0.9), channel="mic")
        result = await matcher.compare(store, int(a["id"]), int(b["id"]))
        assert result["anchor_similarity"] == pytest.approx(0.9, abs=1e-3)
        assert result["best_sample_similarity"] == pytest.approx(0.9, abs=1e-3)
        assert result["channels"]["mic"]["similarity"] == pytest.approx(0.9, abs=1e-3)
        assert result["channels"]["mic"]["samples"] == [1, 1]
        assert "建议合并" in result["merge_hint"]  # 0.9 ≥ 合并阈值 0.70

    async def test_compare_distant_pair_below_merge_line(self, store: AudioStore) -> None:
        a = await matcher.enroll(store, "张三", vec(0))
        b = await matcher.enroll(store, "李四", vec(1))
        result = await matcher.compare(store, int(a["id"]), int(b["id"]))
        assert result["anchor_similarity"] == pytest.approx(0.0, abs=1e-6)
        assert "谨慎合并" in result["merge_hint"]

    async def test_compare_unknown_speaker_rejected(self, store: AudioStore) -> None:
        a = await matcher.enroll(store, "张三", vec(0))
        with pytest.raises(ValueError):
            await matcher.compare(store, int(a["id"]), 9999)


class TestEnrollSamples:
    async def test_multi_vector_enrollment(self, store: AudioStore) -> None:
        """多向量注册：首条建档，其余入池，返回统计。"""
        voiced = [(vec(0), 3000), (tilted(0, 0.9), 2000), (tilted(0, 0.85), 1500)]
        result = await matcher.enroll_samples(store, "张三", voiced)
        assert result["samples_enrolled"] == 3
        assert result["sample_rejected"] is False
        assert len(await store.list_samples(int(result["speaker"]["id"]))) == 3

    async def test_alien_vector_flagged(self, store: AudioStore) -> None:
        """同名档案混入异人向量：相干门拒入并置 sample_rejected。"""
        await matcher.enroll(store, "张三", vec(0))
        result = await matcher.enroll_samples(
            store, "张三", [(vec(0), 1000), (vec(9), 1000)])
        assert result["sample_rejected"] is True
        assert len(await store.list_samples(int(result["speaker"]["id"]))) == 2
