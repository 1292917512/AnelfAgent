"""用旧工程发布临时索引，再经新版宿主验证首次读取、失败恢复和后续写入。"""

from __future__ import annotations

import os
import subprocess
from importlib.metadata import version
from pathlib import Path

import pytest
from helpers import cognee_upgrade

from core.path import ConfigPaths

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.getenv("COGNEE_INTEGRATION") != "1" or not os.getenv("COGNEE_PREVIOUS_PROJECT"),
                       reason="需要配置模型以及含锁定环境的旧工程 COGNEE_PREVIOUS_PROJECT"),
]


@pytest.fixture
def previous_index(tmp_path: Path) -> Path:
    previous = Path(os.environ["COGNEE_PREVIOUS_PROJECT"]).resolve(strict=True)
    python = previous / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    root = tmp_path / "index"
    subprocess.run([str(python), cognee_upgrade.__file__, str(root), version("cognee")],
                   cwd=previous, check=True, timeout=540,
                   env={**os.environ, "PYTHONPATH": str(previous),
                        "ANELF_CONFIG_DIR": str(Path(ConfigPaths.LLM_CLIENTS).resolve().parent),
                        "ANELF_DATA_DIR": str(tmp_path / "previous-data")})
    return root


@pytest.mark.timeout(900)
async def test_upgrade_restores_previous_publication_and_reopens_new_commit(previous_index: Path) -> None:
    client = cognee_upgrade.index_client(previous_index)
    try:
        dataset, = await client.list_datasets()
        dataset_id = dataset["id"]
        before = {row["label"]: row["id"] for row in await client.list_data(dataset_id)}
        assert before.keys() == cognee_upgrade.SAMPLES.keys()
        await client.verify_graph_documents(dataset_id, list(before.values()))
        assert client._checkpoints is not None
        committed = client._checkpoints.state["committed"]
        baseline = client._checkpoints.read_manifest()
        assert baseline is not None
        survivor = baseline["datasets"][dataset_id]["documents"][before["amber"]]
        assert survivor["processed"] and survivor["chunks"] and survivor["source_digest"]

        with pytest.raises(RuntimeError, match="模拟发布中断"):
            async with client.write_transaction():
                await client.delete_data(dataset_id, before["mint"])
                raise RuntimeError("模拟发布中断")
        assert client._checkpoints.state["committed"] == committed
        assert {row["label"]: row["id"] for row in await client.list_data(dataset_id)} == before
        await client.verify_graph_documents(dataset_id, list(before.values()))
        await client.delete_data(dataset_id, before["mint"])
    finally:
        await client.close()

    reopened = cognee_upgrade.index_client(previous_index)
    try:
        row, = await reopened.list_data(dataset_id)
        assert row["id"] == before["amber"] and row["external_metadata"]["anelf_content_hash"] == survivor["content_hash"]
        assert reopened._checkpoints is not None
        proof = reopened._checkpoints.read_manifest()
        assert proof is not None and proof["datasets"][dataset_id]["documents"] == {row["id"]: survivor}
        hits = await reopened.recall("琥珀塔部署在哪里？", query_type=reopened.search_type("CHUNKS"),
                                    datasets=[cognee_upgrade.DATASET], node_name=["amber"], top_k=3, auto_route=False)
        assert any("苏州" in hit.content for hit in hits)
    finally:
        await reopened.close()
