# AnelfAgent 0.4.1

本版修复了项目迁移后 Python 再次占用旧目录的问题。旧版会搬走 Cognee 的数据文件，但配置中保存的绝对路径仍可能指向原目录，导致服务启动时又在那里创建锁文件和日志。

- 同盘移动和跨盘复制都会更新项目内的数据目录、工作区、Cognee 和本地存储卷路径。项目外的存储位置继续使用原地址。
- 已切换项目目录时，如果写配置被打断，重新打开 APP 会继续处理。待执行的数据迁移和卷恢复记录也会指向新位置，配置处理完毕后才登记新项目并清理跨盘副本。
- 桌面安装器使用镜像下载依赖时会遵循锁文件指定的 Git 来源。
- Windows 上的召回判断耗时改用高精度计时器，短操作的毫秒数显示更准确。

如果已经用旧版搬过项目，且旧目录仍被占用，请先在管理界面停止服务，再核对两边的数据。确认目标项目已有完整的默认 Cognee 数据后，可以将目标项目 `config/cognee.json` 的 `data_root` 设为 `config/memory/cognee`。自定义存储位置的项目请填写实际目录。

## 安装包

| 系统 | 下载文件 |
| --- | --- |
| Windows x64 | `AnelfAgent-0.4.1-win-x64.exe` |
| macOS Intel | `AnelfAgent-0.4.1-mac-x64.dmg` |
| macOS Apple Silicon | `AnelfAgent-0.4.1-mac-arm64.dmg` |
| Linux x64 | `AnelfAgent-0.4.1-linux-x86_64.AppImage` |
| Ubuntu / Debian x64 | `AnelfAgent-0.4.1-linux-amd64.deb` |

下载后可用同页的 `SHA256SUMS.txt` 核对安装包。Windows 安装包未签名，macOS 安装包未经 Apple 公证。

[查看从 v0.4.0 到 v0.4.1 的源码变更](https://github.com/1292917512/AnelfAgent/compare/v0.4.0...v0.4.1)
