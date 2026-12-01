"""用待升级工程自己的解释器和运行依赖创建已发布的旧索引。"""

from __future__ import annotations

import asyncio
import hashlib
import sys
from importlib.metadata import version
from pathlib import Path

from packaging.version import Version

from agent.memory.cognee.client import CogneeClient
from agent.memory.cognee.config import load_cognee_config

DATASET = "anelf_upgrade"
SAMPLES = {"mint": "岚舟维护薄荷塔，部署在杭州。", "amber": "岚舟也维护琥珀塔，部署在苏州。"}


def index_client(root: Path) -> CogneeClient:
    config = load_cognee_config()
    config.enabled = True
    config.data_root = str(root)
    config.timeout_seconds, config.pipeline_timeout_seconds = 120, 360
    return CogneeClient(config)


async def _seed(root: Path) -> None:
    client = index_client(root)
    try:
        items = []
        for label, text in SAMPLES.items():
            digest = hashlib.sha256(text.encode()).hexdigest()
            items.append(await client.make_data_item(text, label=label, dataset_name=DATASET,
                                                     node_set=[label], external_metadata={"anelf_content_hash": digest}))
        async with client.write_transaction():
            result = await client.add(items, dataset_name=DATASET, incremental_loading=True)
            await client.cognify(datasets=[DATASET], incremental_loading=True)
            await client.verify_graph_documents(result["dataset_id"], [item.data_id for item in items])
    finally:
        await client.close()


if __name__ == "__main__":
    if Version(version("cognee")) >= Version(sys.argv[2]):
        raise ValueError("旧环境必须安装早于待验证版本的 Cognee")
    asyncio.run(_seed(Path(sys.argv[1])))
