#!/bin/bash
# macOS 登录自启：把 start.sh 守护循环登记为当前用户的 LaunchAgent。
#
# 用法：
#   scripts/launch_agent.sh install    # 生成并加载 plist；已加载时会重启服务
#   scripts/launch_agent.sh uninstall  # 停止任务并删除 plist（应用优雅关停）
#   scripts/launch_agent.sh status     # 查看任务状态
#   scripts/launch_agent.sh print      # 只输出将生成的 plist，不写入不加载
#
# 分工：launchd 负责登录时拉起，以及 start.sh 自身失败退出后的定时重试；
# start.sh 继续负责应用的崩溃退避与热重启。PATH 取自执行本脚本时的环境，
# 请在 uv、npm 可用的终端里运行；工具位置变化后重新 install。

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.anelf.agent"
DOMAIN="gui/$(id -u)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$ROOT/logs/startup.log"
RESTART_INTERVAL=30   # start.sh 失败退出后 launchd 的重试间隔（秒）
STOP_TIMEOUT=120      # 停止任务时等待应用优雅关停的预算（秒），超时才会被强杀

usage() {
    echo "用法: $0 install|uninstall|status|print" >&2
    exit 2
}

xml_escape() {
    printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

render_plist() {
    local root log path lang
    root="$(xml_escape "$ROOT")"
    log="$(xml_escape "$LOG")"
    path="$(xml_escape "$PATH")"
    lang="$(xml_escape "${LANG:-en_US.UTF-8}")"
    cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$root/start.sh</string>
    </array>
    <key>WorkingDirectory</key>
    <string>$root</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>$path</string>
        <key>LANG</key>
        <string>$lang</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <!-- 只在 start.sh 以非零退出时重试；主动停止保持停止 -->
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
    <key>ThrottleInterval</key>
    <integer>$RESTART_INTERVAL</integer>
    <key>ExitTimeOut</key>
    <integer>$STOP_TIMEOUT</integer>
    <key>StandardOutPath</key>
    <string>$log</string>
    <key>StandardErrorPath</key>
    <string>$log</string>
</dict>
</plist>
EOF
}

install() {
    [ "$(uname -s)" = "Darwin" ] || { echo "登录自启仅支持 macOS（launchd）" >&2; exit 1; }
    [ -f "$ROOT/start.sh" ] || { echo "找不到 start.sh: $ROOT" >&2; exit 1; }
    if ! command -v uv >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
        echo "警告：当前环境找不到 uv 或 npm，服务可能无法启动；请在工具齐全的终端里重新 install" >&2
    fi
    mkdir -p "$(dirname "$PLIST")" "$ROOT/logs"
    # 先卸载再登记：已加载时等同重启服务，也让 plist 的修改立即生效。
    # 卸载是异步的，旧任务还在关停时立即重新加载会被 launchd 拒绝
    if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
        launchctl bootout "$DOMAIN/$LABEL"
        for _ in $(seq 1 300); do
            launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || break
            sleep 0.5
        done
        if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
            echo "旧任务仍在关停，未能重新登记；稍后重试" >&2
            exit 1
        fi
    fi
    render_plist > "$PLIST.tmp"
    plutil -lint "$PLIST.tmp" >/dev/null
    mv "$PLIST.tmp" "$PLIST"
    launchctl enable "$DOMAIN/$LABEL"
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "已登记登录自启: $PLIST"
    echo "环境 PATH: $PATH"
    echo "日志: $LOG    状态: $0 status    取消: $0 uninstall"
}

uninstall() {
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "已取消登录自启；正在关停的应用最多需要 ${STOP_TIMEOUT}s 完成优雅关停"
}

status() {
    launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -E 'state = |pid = |last exit code' \
        || echo "未登记或未加载: $PLIST"
}

case "${1:-}" in
    install) install ;;
    uninstall) uninstall ;;
    status) status ;;
    print) render_plist ;;
    *) usage ;;
esac
