"""解析 pip install 的有效主索引，不加载目标环境的 pip 模块。

模型看到环境工具返回的生效来源、禁用状态和去除用户信息、查询串的索引地址。
Token 影响仅为查询时的两个状态字段，不注入配置原文。
缓存影响限于动态工具结果，不修改稳定前缀。
"""

from __future__ import annotations

import ast
from urllib.parse import urlsplit

PIP_MIRRORS = {
    "官方源": "https://pypi.org/simple/",
    "清华大学": "https://pypi.tuna.tsinghua.edu.cn/simple/",
    "阿里云": "https://mirrors.aliyun.com/pypi/simple/",
    "豆瓣": "https://pypi.douban.com/simple/",
    "中科大": "https://pypi.mirrors.ustc.edu.cn/simple/",
    "华为云": "https://mirrors.huaweicloud.com/repository/pypi/simple/",
    "腾讯云": "https://mirrors.cloud.tencent.com/pypi/simple/",
    "网易": "https://mirrors.163.com/pypi/simple/",
}

_SECTIONS = ("global", "install", ":env:")
_KEYS = {f"{section}.{option}" for section in _SECTIONS for option in ("index-url", "no-index", "trusted-host")}


def parse_options(output: str) -> dict[str, str]:
    """读取 pip config list 中相关项的字符串表示，包括多行 trusted-host。"""
    options: dict[str, str] = {}
    for line in output.splitlines():
        key, sep, value = line.strip().partition("=")
        if key not in _KEYS or not sep:
            continue
        value = value.strip()
        if value.startswith(("'", '"')):
            value = ast.literal_eval(value)
            if not isinstance(value, str):
                raise ValueError("pip 配置值类型异常")
        options[key] = value.strip()
    return options


def _option(options: dict[str, str], name: str) -> tuple[str, str]:
    for section in reversed(_SECTIONS):
        if value := options.get(f"{section}.{name}"):
            return value, "environment" if section == ":env:" else section
    return "", "default"


def install_index(options: dict[str, str]) -> dict[str, object]:
    """按环境变量、安装子命令、全局配置的优先级解析，独立计算 no-index。"""
    flag, flag_source = _option(options, "no-index")
    flag = flag.casefold()
    disabled = flag in {"y", "yes", "t", "true", "on", "1"}
    if not disabled and flag not in {"", "n", "no", "f", "false", "off", "0"}:
        raise ValueError("pip no-index 配置不是布尔值")
    raw, source = _option(options, "index-url")
    url = None
    mirror = None if disabled else "官方源"
    if raw and not disabled:
        parts = urlsplit(raw)
        if not parts.scheme or (parts.scheme != "file" and not parts.hostname):
            raise ValueError("pip 主索引地址不完整")
        host = parts.netloc.rsplit("@", 1)[-1].lower()
        url = parts._replace(netloc=host, query="", fragment="").geturl()
        mirror = next((label for label, known in PIP_MIRRORS.items()
                       if known.rstrip("/") == url.rstrip("/")), "自定义源")
    hosts = (host for section in _SECTIONS for host in options.get(f"{section}.trusted-host", "").split())
    return {
        "index_url": url, "current_mirror": mirror, "index_disabled": disabled,
        "index_source": flag_source if disabled else source, "trusted_hosts": list(dict.fromkeys(hosts)),
    }
