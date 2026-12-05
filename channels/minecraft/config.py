"""Minecraft 聊天桥接配置。"""

from pydantic import Field

from agent.channel.group_trigger import GroupMentionConfig


class MinecraftConfig(GroupMentionConfig):
    """连接现有 Minecraft MCP 执行器的频道配置。"""

    enabled: bool = Field(default=False, description="启用 Minecraft 游戏聊天")
    mcp_server: str = Field(default="minecraft", min_length=1, description="插件注册的 MCP 服务名")
    server_id: str = Field(default="local", pattern=r"^[a-zA-Z0-9_-]+$", description="世界标识，用于隔离会话")
    bot_username: str = Field(default="AnelfBot", description="机器人游戏名，用于过滤自身消息和识别 @")
    allowed_players: list[str] = Field(
        default_factory=list,
        description="允许交互的玩家名，空列表表示本服全部玩家",
        json_schema_extra={"value_type": "json"},
    )
    owner_player: str = Field(
        default="",
        description="Minecraft 世界房主名称；为空时不强行猜测房主",
    )
    auto_authorize_online_players: bool = Field(
        default=False,
        description="是否允许当前服务器在线玩家直接触发陪玩；关闭时仅房主和 allowed_players 生效",
    )
    require_mention: bool = Field(
        default=False,
        description="公聊按 @ 和未提及触发概率唤醒。关闭时允许的玩家每次发言均可唤醒",
    )
    poll_interval_seconds: float = Field(
        default=1.0,
        ge=0.25,
        le=30,
        description="游戏聊天事件轮询间隔",
        json_schema_extra={"unit": "s", "min": 0.25, "max": 30, "advanced": True},
    )
    reflexes_enabled: bool = Field(
        default=True,
        description="执行器本地生存反应（受伤避险、上浮、脱困、进食）：零模型调用，手动停止后禁止自动移动",
    )
    reflex_interval_seconds: float = Field(
        default=0.25,
        ge=0.1,
        le=10,
        description="执行器本地观察间隔；生命与氧气事件即时检查，不依赖聊天轮询",
        json_schema_extra={"unit": "s", "min": 0.1, "max": 10, "advanced": True},
    )
    auto_connect: bool = Field(
        default=False,
        description="发现局域网世界且 bot 未连接时自动进服待命（进服会短暂占用游戏，发生在开世界时而非对话中途）",
    )
    autonomous_worker: bool = Field(
        default=True,
        description=(
            "进服即自动开工：执行器确定性循环采集并按组向模型汇报，模型只裁决继续/停止；"
            "玩家对话不打断作业，!stop 暂停、!resume 恢复。关闭时回退自主生活方式"
        ),
    )
    worker_item: str = Field(
        default="auto",
        pattern=r"^[a-z0-9_]{1,32}$",
        description=(
            "自主作业采集目标：auto=生存启动（泥土最多保有 64 个；原木合计达到 8 个后准备工作台和木镐，"
            "采 3 个圆石升级石镐，再补齐各 64 个泥土、原木与圆石；已有可用镐则复用；全部自然树干原木整树采集，"
            "放不进预算的树整棵跳过不留悬空）；或指定单一资源名（dirt、cobblestone、某种原木等）"
        ),
    )
    worker_stack_size: int = Field(
        default=64,
        ge=1,
        le=64,
        description="每组汇报数量：每完成一组向模型汇报一次；执行器单任务时间预算可能提前结束一组，按实际入包数汇报",
    )
    worker_poll_seconds: float = Field(
        default=3.0,
        ge=1.0,
        le=30.0,
        description="自主作业进度轮询间隔",
        json_schema_extra={"unit": "s", "min": 1, "max": 30, "advanced": True},
    )
    worker_judgment_gate: bool = Field(
        default=True,
        description=(
            "自主作业汇报先经 Jev 判断门卫预判：例行完成汇报高置信跳过模型裁决轮"
            "（也不再逐组播报），异常或值得播报的仍交模型；未配置判断服务时自动休眠"
        ),
    )
    autonomous_lifestyle: bool = Field(
        default=True,
        description="玩家空闲时允许角色自主生活：补给、完整砍树、制作装备、短程挖矿、建造和探索；!stop 会暂停，!resume 恢复",
    )
    autonomous_interval_seconds: float = Field(
        default=300.0,
        ge=60,
        le=3600,
        description="自主生活两轮之间的最短间隔",
        json_schema_extra={"unit": "s", "min": 60, "max": 3600, "advanced": True},
    )
    autonomous_idle_seconds: float = Field(
        default=90.0,
        ge=30,
        le=3600,
        description="玩家停止发言后等待多久才开始自主生活",
        json_schema_extra={"unit": "s", "min": 30, "max": 3600, "advanced": True},
    )


CONFIG_MODEL = MinecraftConfig
