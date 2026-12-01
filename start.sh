#!/usr/bin/env bash
# AnelfTools 启动脚本 (macOS / Linux)

ROOT="$(cd "$(dirname "$0")" && pwd)"
ROOT="${ANELF_PROJECT_ROOT:-$ROOT}"
cd "$ROOT" || exit 1

CONTROL_ACTION=""
case "${1:-}" in
    --manager) CONTROL_ACTION="web" ;;
    stop|restart|update|status) CONTROL_ACTION="$1" ;;
esac
if [ -n "$CONTROL_ACTION" ]; then
    if [ -x "$ROOT/.venv/bin/python" ]; then
        exec "$ROOT/.venv/bin/python" -m app --root "$ROOT" "$CONTROL_ACTION"
    fi
    if command -v uv >/dev/null 2>&1; then
        exec uv run --no-project --python 3.12 python -m app --root "$ROOT" "$CONTROL_ACTION"
    fi
    if command -v python3 >/dev/null 2>&1; then
        exec python3 -m app --root "$ROOT" "$CONTROL_ACTION"
    fi
    exec python -m app --root "$ROOT" "$CONTROL_ACTION"
fi

# 守护循环身份登记：restart.sh 先停守护再停 python（缺此登记时守护无
# 感知，会在 python 被杀后立刻重新拉起、与新实例竞态互杀）
mkdir -p "$ROOT/logs"
if [ -f "$ROOT/logs/anelf_guardian.pid" ] && kill -0 "$(cat "$ROOT/logs/anelf_guardian.pid")" 2>/dev/null; then
    echo "已有守护进程，先运行 bash stop.sh 安全关闭，或等待退出后再启动。"
    exit 1
fi
echo $$ > "$ROOT/logs/anelf_guardian.pid"
trap '[ "$(cat "$ROOT/logs/anelf_guardian.pid" 2>/dev/null)" != "$$" ] || rm -f "$ROOT/logs/anelf_guardian.pid"' EXIT

echo ""
echo "  ┌─────────────────────────────────────┐"
echo "  │          AnelfAgent                  │"
echo "  └─────────────────────────────────────┘"
echo ""

# APP 已通过所选源完成同步，直接复用 uv 管理的项目环境。
if [ "${ANELF_ENV_READY:-}" = "1" ] && [ -x "$ROOT/.venv/bin/python" ] && [ -f "$ROOT/web/frontend/dist/index.html" ]; then
    RUN_CMD=("$ROOT/.venv/bin/python")
    ENV_READY=1
elif command -v uv &>/dev/null; then
    RUN_CMD=(uv run python)
    echo "  [运行器] $(uv --version 2>&1 | head -1)"

    echo "  [环境]   正在同步 Python 依赖..."
    if uv sync; then
        echo "  [环境]   Python 依赖已就绪"
    else
        echo "  [警告]   uv sync 失败，将使用当前环境继续"
    fi
elif command -v python3 &>/dev/null; then
    RUN_CMD=(python3)
    echo "  [运行器] $(python3 --version 2>&1)"
elif command -v python &>/dev/null; then
    RUN_CMD=(python)
    echo "  [运行器] $(python --version 2>&1)"
else
    echo "  [错误] 未找到 uv 或 python，请先安装运行环境"
    echo "         uv 安装: https://github.com/astral-sh/uv"
    exit 1
fi

# 同步前端依赖
FRONTEND_DIR="$ROOT/web/frontend"
if [ "${ENV_READY:-}" != "1" ] && [ -f "$FRONTEND_DIR/package.json" ] && command -v npm &>/dev/null; then
    echo "  [环境]   正在同步前端依赖..."
    if npm install --prefix "$FRONTEND_DIR" --silent 2>/dev/null; then
        echo "  [环境]   前端依赖已就绪"
    else
        echo "  [警告]   npm install 失败，前端功能可能异常"
    fi
fi

echo ""
echo "  [目录] $ROOT"
echo ""
echo "  WebUI 地址: http://127.0.0.1:8092/webui/"
echo "  按 Ctrl+C 停止服务"
echo "  ─────────────────────────────────────────"
echo ""

# ── 崩溃守护 ─────────────────────────────────────────────────────────
# 崩溃退出码（128+信号号）自动重新拉起；SIGKILL=137 / SIGTERM=143 属
# 外部主动终止（含 restart.sh 替换），不自动重启。SIGBUS 编号平台不同。
#
# 脚本退出码是与外层守护（launchd 等）的契约：主动停止与崩溃保护上限为 0，
# 其余异常退出码原样返回，由外层决定是否重试。
if [ "$(uname -s)" = "Linux" ]; then
    CRASH_CODES="132 133 134 135 136 139"
    SIGBUS_CODE=135
else
    CRASH_CODES="132 133 134 136 138 139"
    SIGBUS_CODE=138
fi
MAX_CRASH_COUNT=5        # 连续崩溃达上限后停止自动拉起（防崩溃循环烧资源）
STABLE_RUN_SECONDS=600   # 运行超过该时长视为偶发崩溃，重置崩溃计数

_signal_name() {
    case $1 in
        132) echo "SIGILL" ;;
        133) echo "SIGTRAP" ;;
        134) echo "SIGABRT" ;;
        136) echo "SIGFPE" ;;
        "$SIGBUS_CODE") echo "SIGBUS" ;;
        139) echo "SIGSEGV" ;;
        *) echo "" ;;
    esac
}

_write_crash_state() {
    # 供重启后 AI 上下文注入（core/crash_report.py collect_previous_crash）与运维面板展示
    mkdir -p "$ROOT/logs"
    printf '{"exit_code": %d, "signal": "%s", "crashed_at": "%s", "crash_count": %d}\n' \
        "$1" "$2" "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$3" > "$ROOT/logs/crash_state.json"
}

CRASH_COUNT=0
_app_pid=""
_TERMINATED=0
# 外层守护（launchd）与 stop.sh 只保证通知到守护本身：收到终止信号立即转给应用，
# 应用优雅关停后不再拉起，并以 0 退出表示主动停止而非故障。
# 后台子进程默认忽略 SIGINT/SIGQUIT，终端的 Ctrl+C / Ctrl+\ 也经这里转成终止信号。
_terminate() {
    _TERMINATED=1
    [ -n "$_app_pid" ] && kill -TERM "$_app_pid" 2>/dev/null
}
trap _terminate TERM INT QUIT

while true; do
    if [ "$_TERMINATED" -eq 1 ]; then
        echo ""
        echo "  [停止] 守护收到终止信号，不再拉起"
        break
    fi
    START_TS=$(date +%s)
    # <&0：非交互 shell 会把后台子进程的标准输入接到 /dev/null，终端交互频道需要原样保留
    "${RUN_CMD[@]}" "${ANELF_LAUNCH_ENTRY:-launch.py}" "$@" <&0 &
    _app_pid=$!
    [ "$_TERMINATED" -eq 1 ] && _terminate   # 信号恰在启动窗口到达：补发给刚起的应用
    wait "$_app_pid"
    EXIT_CODE=$?
    # wait 被信号陷阱打断时应用通常还在关停：继续等它给出真正的退出码
    if [ "$EXIT_CODE" -gt 128 ] && kill -0 "$_app_pid" 2>/dev/null; then
        wait "$_app_pid"
        EXIT_CODE=$?
    fi
    _app_pid=""
    # 应用退出前收到过终止信号：不按它的退出码处置，交由循环顶部统一收尾
    [ "$_TERMINATED" -eq 1 ] && continue

    if [ $EXIT_CODE -eq 42 ]; then
        echo ""
        echo "  [重启] 收到重启信号，3 秒后重新启动..."
        CRASH_COUNT=0
        sleep 3
        echo "  [重启] 正在重新启动..."
        echo ""
        continue
    fi

    IS_CRASH=0
    for code in $CRASH_CODES; do
        if [ $EXIT_CODE -eq $code ]; then
            IS_CRASH=1
            break
        fi
    done

    if [ $IS_CRASH -eq 1 ]; then
        END_TS=$(date +%s)
        if [ $((END_TS - START_TS)) -ge $STABLE_RUN_SECONDS ]; then
            CRASH_COUNT=1   # 长时间稳定运行后的单次崩溃：重新计数
        else
            CRASH_COUNT=$((CRASH_COUNT + 1))
        fi
        SIG_NAME=$(_signal_name "$EXIT_CODE")
        _write_crash_state "$EXIT_CODE" "$SIG_NAME" "$CRASH_COUNT"
        if [ $CRASH_COUNT -ge $MAX_CRASH_COUNT ]; then
            echo ""
            echo "  [!] 崩溃保护：连续 $CRASH_COUNT 次崩溃（${SIG_NAME:-退出码 $EXIT_CODE}），停止自动拉起"
            echo "      崩溃状态已写入 logs/crash_state.json，请排查后手动启动"
            # 以 0 退出等待人工排查，不让外层守护无限重试
            break
        fi
        BACKOFF=$((5 * CRASH_COUNT))
        [ $BACKOFF -gt 60 ] && BACKOFF=60
        echo ""
        echo "  [!] 进程崩溃（${SIG_NAME:-未知信号}，退出码 $EXIT_CODE），${BACKOFF}s 后自动重新拉起（连续第 $CRASH_COUNT 次）"
        sleep $BACKOFF
        echo "  [重启] 正在重新启动..."
        echo ""
        continue
    fi

    if [ $EXIT_CODE -eq 130 ] || [ $EXIT_CODE -eq 143 ]; then
        echo ""
        echo "  [停止] 服务已停止（退出码 $EXIT_CODE）"
        break
    fi

    if [ $EXIT_CODE -eq 137 ]; then
        echo ""
        echo "  [停止] 进程被外部终止（SIGKILL），不自动重启"
        break
    fi

    if [ $EXIT_CODE -ne 0 ]; then
        echo ""
        echo "  [!] 服务异常退出，错误码: $EXIT_CODE"
        # 守护放弃：交由外层守护决定是否重试
        exit "$EXIT_CODE"
    fi
    break
done

# 走到这里都是主动停止（Ctrl+C、终止信号、外部结束），不算守护故障
exit 0
