"""解释器、环境管理器和包清单检测。

模型看到指定解释器的环境、包版本和实际命令回执，未知的安装来源留空。
Token 影响仅限环境工具结果，不增加常驻说明。
缓存影响限于动态回执，安装后的查询重新读取环境。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import platform
import re
import sys
import sysconfig
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

from core.async_helper import AsyncHelper
from core.command import CommandResult, run_command, which_tool
from core.log import log
from core.python_env import clear_env_cache, detect_env_manager, python_prefix

dual_mode = AsyncHelper.dual_mode


def _is_host(executable: str) -> bool:
    """按解释器入口比较。不同虚拟环境的符号链接可能指向同一个底层文件。"""
    return Path(executable).absolute() == Path(sys.executable).absolute()


@dual_mode
def is_pip_available(python_path: Optional[str] = None) -> bool:
    """当前环境直接检查模块，其他解释器自行报告状态。不缓存缺失或超时。"""
    python_exe = python_path or sys.executable
    if _is_host(python_exe):
        return importlib.util.find_spec("pip") is not None
    if not Path(python_exe).is_file():
        return False
    return run_command(
        [python_exe, "-m", "pip", "--version"], timeout_sec=5, expected_returncodes=(1,),
    ).ok


def clear_pip_cache() -> None:
    """包环境变动后使模块发现与文件标记同步失效。"""
    importlib.invalidate_caches()
    clear_env_cache()


@dual_mode
def get_python_info() -> Dict[str, Any]:
    """读取当前进程实际使用的 Python 路径、包目录和包管理器。"""
    manager = detect_env_manager(sys.executable)
    venv = hasattr(sys, "real_prefix") or sys.base_prefix != sys.prefix
    available = is_pip_available(sys.executable)
    pip_version = None
    if available:
        try:
            pip_version = metadata.version("pip")
        except metadata.PackageNotFoundError:
            log("pip 模块可见，但未找到包版本元数据", "DEBUG")
    return {
        "python_path": sys.executable,
        "python_version": platform.python_version(),
        "python_version_info": sys.version,
        "pip_version": pip_version,
        "pip_available": available,
        "venv_active": venv,
        "venv_path": sys.prefix if venv else None,
        "site_packages": sysconfig.get_path("purelib"),
        "managed_by": manager["manager"],
        "package_advice": "该环境由 uv 管理，项目依赖由 pyproject.toml 和 uv.lock 跟踪。" if manager["uv_managed"] else None,
    }


@dual_mode
def find_python_installations() -> List[Dict[str, Any]]:
    """列出 PATH 中的 Python 入口，按路径去重后才查询版本。"""
    commands = ["python", "python3", *(f"python3.{minor}" for minor in range(8, max(14, sys.version_info.minor) + 1))]
    installations: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for command in commands:
        path = which_tool(command)
        if not path or Path(path) in seen:
            continue
        seen.add(Path(path))
        version = get_python_version_info(path)
        if version:
            installations.append({"command": command, "path": path, "version": version["version"],
                                  "version_info": version["full_version"]})
    return installations


@dual_mode
def get_python_version_info(python_path: str) -> Optional[Dict[str, str]]:
    """读取当前或其他解释器的版本，不为当前进程重复启动子进程。"""
    if _is_host(python_path):
        version = platform.python_version()
        return {"version": version, "full_version": f"Python {version}"}
    result = run_command([python_path, "--version"], timeout_sec=3)
    line = result.stdout.strip() or result.stderr.strip()
    match = re.search(r"Python (\d+\.\d+\.\d+)", line)
    return {"version": match.group(1), "full_version": line} if result.ok and match else None


@dual_mode
def is_conda_installed() -> Tuple[bool, Optional[str], Optional[str]]:
    """检测当前 PATH 的 Conda 命令。"""
    path = which_tool("conda")
    if not path:
        return False, None, None
    result = run_command([path, "--version"], timeout_sec=4)
    return True, path, (result.stdout or result.stderr).strip() if result.ok else None


@dual_mode
def list_conda_environments() -> List[Dict[str, Any]]:
    """按完整前缀读取环境，保留含空格的路径和同名环境。"""
    conda = which_tool("conda")
    if not conda:
        return []
    result = run_command([conda, "env", "list", "--json"], timeout_sec=6)
    if not result.ok:
        return []
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        log("Conda 未返回有效的环境清单 JSON", "DEBUG")
        return []
    if not isinstance(data, dict) or not isinstance(data.get("envs"), list):
        return []
    active = data.get("active_prefix") or os.environ.get("CONDA_PREFIX")
    base = data.get("root_prefix")
    environments: list[dict[str, Any]] = []
    for path in data["envs"]:
        if not isinstance(path, str) or not path or not Path(path).is_dir():
            continue
        prefix = Path(path)
        python = prefix / ("python.exe" if os.name == "nt" else "bin/python")
        version = get_python_version_info(str(python)) if python.is_file() else None
        environments.append({
            "name": "base" if isinstance(base, str) and base and prefix == Path(base) else prefix.name,
            "path": path,
            "python_version": version["version"] if version else None,
            "is_active": isinstance(active, str) and bool(active) and prefix == Path(active),
        })
    return environments


@dual_mode
def get_installed_packages(python_path: Optional[str] = None) -> List[Dict[str, str]]:
    """读取指定环境的包，由环境管理器列出，未配置管理器时仍可读取本进程元数据。"""
    python = python_path or sys.executable
    if not Path(python).is_file():
        log(f"无法定位 Python 解释器: {python}", "WARNING")
        return []
    manager = detect_env_manager(python)["manager"]
    if manager == "uv" and (uv := which_tool("uv")):
        packages = _read_packages([uv, "pip", "list", "--python", python, "--format", "json"])
        if packages is not None:
            return packages
    if manager == "conda" and (conda := which_tool("conda")):
        packages = _read_packages([conda, "list", "--prefix", str(python_prefix(python)), "--json"])
        if packages is not None:
            return packages
    if is_pip_available(python):
        packages = _read_packages([python, "-m", "pip", "list", "--format=json", "--disable-pip-version-check"])
        if packages is not None:
            return packages
    if _is_host(python):
        installed = {dist.name: dist.version for dist in metadata.distributions() if dist.name}
        return [{"name": name, "version": installed[name]} for name in sorted(installed, key=str.casefold)]
    log(f"无法读取指定环境的包清单: {python}", "WARNING")
    return []


def _read_packages(command: list[str]) -> list[dict[str, str]] | None:
    """统一解析管理器的 JSON 输出，区分空环境和读取失败。"""
    result = run_command(command, timeout_sec=15)
    if not result.ok:
        return None
    try:
        packages = json.loads(result.stdout)
    except json.JSONDecodeError:
        log(f"{command[0]} 未返回有效的包清单 JSON", "DEBUG")
        return None
    if not isinstance(packages, list):
        return None
    return [{"name": pkg["name"], "version": str(pkg.get("version") or "")}
            for pkg in packages if isinstance(pkg, dict) and isinstance(pkg.get("name"), str) and pkg["name"]]


@dual_mode
def get_comprehensive_uv_info(
    python_path: Optional[str] = None, packages: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """区分 PATH 可执行文件和包清单中的安装记录，不靠目录名猜测安装来源。"""
    package = next((p for p in packages or [] if p.get("name", "").casefold() == "uv"), None)
    uv = which_tool("uv")
    version = None
    if uv:
        result = run_command([uv, "--version"], timeout_sec=3)
        match = re.search(r"uv (\S+)", result.stdout) if result.ok else None
        if match:
            version = match.group(1)
    pipx_version = None
    available, pipx = is_pipx_installed()
    if available and pipx:
        command = [sys.executable, "-m", "pipx"] if pipx == f"{sys.executable} -m pipx" else [pipx]
        result = run_command([*command, "list", "--short"], timeout_sec=5)
        match = re.search(r"(?m)^[ \t]*uv[ \t]+(\S+)", result.stdout) if result.ok else None
        if match:
            pipx_version = match.group(1)
    return {
        "installed": bool(version or package or pipx_version),
        "version": version or (package or {}).get("version") or pipx_version,
        "installed_via": "pip" if package else "pipx" if pipx_version else None,
        "pip_installed": bool(package),
        "pipx_installed": bool(pipx_version),
        "global_available": bool(uv),
    }


@dual_mode
def is_pipx_installed() -> Tuple[bool, Optional[str]]:
    """检测 PATH 或当前解释器可用的 pipx 入口。"""
    if path := which_tool("pipx"):
        return True, path
    if importlib.util.find_spec("pipx") is not None:
        return True, f"{sys.executable} -m pipx"
    return False, None


# ==================== pip 镜像源管理 ====================

# 常用的 pip 镜像源
PIP_MIRRORS = {
    "官方源": "https://pypi.org/simple/",
    "清华大学": "https://pypi.tuna.tsinghua.edu.cn/simple/",
    "阿里云": "https://mirrors.aliyun.com/pypi/simple/",
    "豆瓣": "https://pypi.douban.com/simple/",
    "中科大": "https://pypi.mirrors.ustc.edu.cn/simple/",
    "华为云": "https://mirrors.huaweicloud.com/repository/pypi/simple/",
    "腾讯云": "https://mirrors.cloud.tencent.com/pypi/simple/",
    "网易": "https://mirrors.163.com/pypi/simple/"
}


@dual_mode
def get_pip_config(python_path: Optional[str] = None) -> Dict[str, Any]:
    """获取 pip 配置信息"""
    python_exe = python_path or sys.executable
    log(f"🔧 获取pip配置信息: {python_exe}", "DEBUG")
    
    config_info: Dict[str, Any] = {
        'index_url': None,
        'trusted_hosts': [],
        'config_file': None,
        'current_mirror': '官方源'
    }
    
    # 检查pip可用性
    config_info["pip_available"] = is_pip_available(python_exe)
    if not config_info["pip_available"]:
        config_info["current_mirror"] = None
        return config_info
    
    try:
        # 获取 pip 配置
        log("📋 读取pip配置列表", "DEBUG")
        result = run_command([python_exe, "-m", "pip", "config", "list"], timeout_sec=5)
        if result.ok:
            for line in result.stdout.splitlines():
                line = line.strip()
                if line.startswith('global.index-url='):
                    config_info['index_url'] = line.split('=', 1)[1]
                    log(f"🔗 找到index-url: {config_info['index_url']}", "DEBUG")
                elif line.startswith('global.trusted-host='):
                    trusted_host = line.split('=', 1)[1]
                    config_info['trusted_hosts'].append(trusted_host)
                    log(f"🔒 找到trusted-host: {trusted_host}", "DEBUG")
        else:
            config_info["current_mirror"] = None
            return config_info
        
        # 判断当前使用的镜像源
        if config_info['index_url']:
            # 清理URL格式，移除引号和空格，统一末尾斜杠
            current_url = config_info['index_url'].strip().strip("'\"").rstrip('/').lower()
            log(f"🔍 分析当前镜像源URL: {current_url}", "DEBUG")
            
            found_mirror = False
            for name, url in PIP_MIRRORS.items():
                # 清理预定义URL格式
                clean_url = url.strip().rstrip('/').lower()
                
                # 支持 http 和 https 的灵活匹配
                if current_url == clean_url or \
                   current_url.replace('https://', 'http://') == clean_url.replace('https://', 'http://') or \
                   current_url.replace('http://', 'https://') == clean_url.replace('http://', 'https://'):
                    config_info['current_mirror'] = name
                    found_mirror = True
                    log(f"✅ 匹配到镜像源: {name}", "DEBUG")
                    break
            
            if not found_mirror:
                config_info['current_mirror'] = '自定义源'
                log(f"⚠️ 未匹配到已知镜像源，当前URL: {current_url}", "DEBUG")
        else:
            log("ℹ️ 未设置自定义index-url，使用官方源", "DEBUG")
        
        log(f"✅ pip配置信息获取完成，当前镜像源: {config_info['current_mirror']}", "DEBUG")
        return config_info
    
    except Exception as e:
        log(f"❌ 获取pip配置失败: {str(e)}", "ERROR")
        return config_info


@dual_mode
def set_pip_mirror(mirror_name: str, python_path: Optional[str] = None) -> CommandResult:
    """设置 pip 镜像源"""
    python_exe = python_path or sys.executable
    log(f"🔧 设置pip镜像源: {mirror_name} (Python: {python_exe})", "INFO")
    
    # 检查pip可用性
    if not is_pip_available(python_exe):
        log(f"❌ pip不可用，无法设置镜像源: {python_exe}", "ERROR")
        return CommandResult(
            ok=False,
            stdout="",
            stderr="pip 不可用，无法设置镜像源"
        )
    
    if mirror_name not in PIP_MIRRORS:
        log(f"❌ 不支持的镜像源: {mirror_name}", "ERROR")
        return CommandResult(
            ok=False,
            stdout="",
            stderr=f"不支持的镜像源: {mirror_name}"
        )
    
    mirror_url = PIP_MIRRORS[mirror_name]
    log(f"🔗 镜像源URL: {mirror_url}", "DEBUG")
    
    try:
        # 设置 index-url
        log("🔧 设置index-url配置", "DEBUG")
        result = run_command([python_exe, "-m", "pip", "config", "set", "global.index-url", mirror_url], timeout_sec=10)
        if not result.ok:
            log(f"❌ 设置index-url失败: {result.stderr}", "ERROR")
            return result
        
        # 如果是国内源，添加可信任主机
        if mirror_name != "官方源":
            log("🔒 为国内源添加trusted-host", "DEBUG")
            from urllib.parse import urlparse
            parsed = urlparse(mirror_url)
            hostname = parsed.hostname
            
            if hostname:
                log(f"🔒 添加trusted-host: {hostname}", "DEBUG")
                trust_result = run_command([
                    python_exe, "-m", "pip", "config", "set",
                    "global.trusted-host", hostname
                ], timeout_sec=5)
                # 信任主机失败不影响主要功能
                if not trust_result.ok:
                    log(f"⚠️ 设置信任主机失败: {trust_result.stderr}", "WARNING")
            else:
                log("⚠️ 无法解析镜像源主机名", "WARNING")
        
        log(f"✅ pip镜像源设置完成: {mirror_name}", "INFO")
        return CommandResult(
            ok=True,
            stdout=f"已设置 pip 镜像源为: {mirror_name} ({mirror_url})",
            stderr=""
        )
    
    except Exception as e:
        log(f"❌ 设置镜像源异常: {str(e)}", "ERROR")
        return CommandResult(
            ok=False,
            stdout="",
            stderr=f"设置镜像源失败: {str(e)}"
        )


@dual_mode
def reset_pip_mirror(python_path: Optional[str] = None) -> CommandResult:
    """重置 pip 镜像源到官方源"""
    python_exe = python_path or sys.executable
    log(f"🔄 重置pip镜像源到官方源: {python_exe}", "INFO")
    
    # 检查pip可用性
    if not is_pip_available(python_exe):
        log(f"❌ pip不可用，无法重置镜像源: {python_exe}", "ERROR")
        return CommandResult(
            ok=False,
            stdout="",
            stderr="pip 不可用，无法重置镜像源"
        )
    
    try:
        # 移除 index-url 配置
        log("🗑️ 移除index-url配置", "DEBUG")
        run_command([python_exe, "-m", "pip", "config", "unset", "global.index-url"], timeout_sec=5)

        # 移除 trusted-host 配置
        log("🗑️ 移除trusted-host配置", "DEBUG")
        run_command([python_exe, "-m", "pip", "config", "unset", "global.trusted-host"], timeout_sec=5)
        
        # 即使部分命令失败也认为重置成功
        log("✅ pip镜像源重置完成", "INFO")
        return CommandResult(
            ok=True,
            stdout="已重置 pip 镜像源为官方源",
            stderr=""
        )
    
    except Exception as e:
        log(f"❌ 重置镜像源异常: {str(e)}", "ERROR")
        return CommandResult(
            ok=False,
            stdout="",
            stderr=f"重置镜像源失败: {str(e)}"
        )


def _change_packages(
    action: Literal["install", "uninstall"], packages: list[str], python_path: str | None,
) -> CommandResult:
    """所有写操作与包列表使用相同的目标解释器，不依赖当前目录或已激活环境。"""
    specs = [p.strip() for p in packages if p and p.strip()]
    if not specs:
        return CommandResult(ok=False, stdout="", stderr="未指定包名")
    python = python_path or sys.executable
    if not Path(python).is_file():
        return CommandResult(ok=False, stdout="", stderr=f"Python 解释器不存在: {python}")
    if detect_env_manager(python)["uv_managed"]:
        uv = which_tool("uv")
        if not uv:
            return CommandResult(ok=False, stdout="", stderr="当前虚拟环境由 uv 管理，但未找到 uv 命令")
        command = [uv, "pip", action, "--python", python]
    elif is_pip_available(python):
        command = [python, "-m", "pip", action]
        if action == "uninstall":
            command.append("-y")
    else:
        return CommandResult(ok=False, stdout="", stderr="目标解释器没有可用的包管理器")
    result = run_command([*command, *specs], timeout_sec=600 if action == "install" else 300)
    clear_pip_cache()
    return result


def install_packages(packages: List[str], python_path: Optional[str] = None) -> CommandResult:
    """向指定解释器所在的 Python 环境安装包。"""
    return _change_packages("install", packages, python_path)


def uninstall_packages(packages: List[str], python_path: Optional[str] = None) -> CommandResult:
    """从指定解释器所在的 Python 环境卸载包。"""
    return _change_packages("uninstall", packages, python_path)


# ==================== 综合状态检查 ====================

@dual_mode
def get_python_status() -> Dict[str, Any]:
    """获取完整的 Python 环境状态"""
    log("📊 获取完整Python环境状态", "INFO")
    
    status: Dict[str, Any] = {
        'system_info': {
            'system': platform.system(),
            'architecture': platform.architecture()[0],
            'python_version': platform.python_version()
        },
        'current_python': get_python_info(),
        'python_installations': find_python_installations(),
        'uv_info': get_comprehensive_uv_info(),
        'conda_info': {
            'installed': False,
            'version': None,
            'environments': []
        }
    }
    
    log(f"🖥️ 系统信息: {status['system_info']['system']} {status['system_info']['architecture']}", "DEBUG")
    
    # Conda 信息
    log("🐍 获取Conda信息", "DEBUG")
    conda_installed, conda_path, conda_version = is_conda_installed()
    status['conda_info'] = {
        'installed': conda_installed,
        'path': conda_path,
        'version': conda_version,
        'environments': list_conda_environments() if conda_installed else []
    }
    
    if conda_installed:
        env_count = len(status['conda_info']['environments'])
        log(f"✅ Conda信息获取完成，共 {env_count} 个环境", "DEBUG")
    else:
        log("ℹ️ 系统未安装Conda", "DEBUG")
    
    log("✅ Python环境状态获取完成", "INFO")
    return status
