[返回首页](../README.md)

# 源码与命令行

## 从源码运行

需要 Python 3.9 或更高版本。图形界面需要带 Tk 的 Python 和图形桌面，可用 `python -m tkinter` 检查。安装项目依赖时会安装 Pillow。Linux 和 macOS 请使用前台窗口，`--autostart` 和托盘仅支持 Windows。

```bash
git clone https://github.com/washls/douyin-live-monitor.git
cd douyin-live-monitor
python -m pip install -r requirements.txt
python gui_entry.py
```

Windows 也可以运行 `setup.bat` 安装依赖。

### 常用命令

```bash
# 打开图形界面
python gui_entry.py

# 持续监控全部已启用主播
python monitor.py

# 检测一次后退出
python monitor.py --once

# 测试当前推送范围
python monitor.py --test

# 查看接收目标或测试指定目标
python monitor.py --list-channels
python monitor.py --test-channel CHANNEL_ID

# 查看主播列表
python monitor.py --list-streamers

# 添加主播
python monitor.py --add-streamer "https://www.douyin.com/user/xxxxx" --label "主播名称"
python monitor.py --add-streamer "https://live.bilibili.com/123" --label "B站主播"

# 停用、启用或删除主播
python monitor.py --disable-streamer STREAMER_ID
python monitor.py --enable-streamer STREAMER_ID
python monitor.py --remove-streamer STREAMER_ID --yes

# 查看详细日志或保存原始响应
python monitor.py --verbose
python monitor.py --debug

# 查看版本
python monitor.py --version
```

`--help` 和 `--version` 不读写日志。`--quiet` 隐藏常规监控状态。`--test` 与 `--test-channel` 默认输出脱敏汇总，要求有目标且全部被渠道受理才返回 0。范围为空或部分失败返回 1，渠道 ID 无效返回 2。测试不会保存配置。

持续监控时，在交互终端输入 `q` 并回车或按 `Ctrl+C` 可以停止全部任务。指定主播停止功能目前在 GUI 中提供。关闭输出管道不会停止检测或取消通知。停止时会取消尚未发出的请求，已发出的请求会等待响应或超时。

`--once` 只巡检一轮，等本轮产生的通知汇总完毕后退出，无需按键。未配置主播、没有已启用的主播或任一启用主播未取得结果时，退出码非零。渠道拒绝或超时不改变检测结果。

在 EXE 所在目录打开 PowerShell，按下列示例运行。若已打开图形界面，请先从托盘退出，再执行单次检测。

```powershell
Start-Process -FilePath .\douyin-monitor-v1.9.5.exe -ArgumentList '--once' -NoNewWindow -Wait
Start-Process -FilePath .\douyin-monitor-v1.9.5.exe -ArgumentList '--list-streamers' -NoNewWindow -Wait
```

正式 EXE 使用 Windows GUI 子系统，PowerShell 直接执行时不会自动等待。使用上面的 `Start-Process` 写法可以让命令行输出留在当前终端，并等待任务结束后再返回提示符。

## 监控和投递

GUI 和 CLI 经 `application.create_monitor_service()` 创建服务。每个主播独立判定开播、下播和持续提醒。服务管理共享房间缓存、访问控制器和分发器。独立调用 `DouyinLiveMonitor.check_once()` 和 `MultiChannelNotifier.send()` 仍然同步，后者在任一目标受理时返回真。连接测试要求至少有一个目标并且全部受理。

通过兼容入口 `DouyinLiveMonitor.run()` 托管单主播时，临时解析失败会复用同一检测客户端，退出时再释放。调用方传入的通知器副本只借用原分发器，结束这次监控后，原通知器仍可使用。

分发器按主播和渠道组成的目标分组保序，所有分组共享 4 个发送位置和 256 个待发位置。服务范围的通知使用空主播标识。同级按入队顺序处理，可发的开播优先，挡住下一场开播的前序通知也优先于普通提醒。服务通过运行标识、主播标识、事件标识、递增序号和渠道标识核对报告。只在内存保留最近完成的 256 份报告，不写重放队列。

在仓库根目录运行 `python -m tools.benchmark_push` 可做本机时延对照。该命令使用合成主播和回环 HTTP 服务，不读取配置或使用真实推送凭据。依次测试空闲、四个位置占满、混合慢渠道、队列溢出。输出的时间数组依次为中位数、P95 和最大值，单位为毫秒。

- T0 为主播任务确认开播，T1 为分发器接纳事件，T2 为各渠道开始 POST，T3 为取得结果或发生异常。
- `within_100_ms` 统计 100 毫秒内至少发起一次请求的事件数。空闲组用全部事件作分母，未发送的事件计入 `no_post`。
- `peak_pending` 统计待发目标峰值。满载组先占满四个发送位置，入队后再等 200 毫秒才释放，另有一条普通通知用于测量最长等待。溢出组的未提交结果按目标统计。

## 构建与测试

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
python -m ruff check .
python -m PyInstaller --clean --noconfirm douyin-monitor.spec
```

Windows CI 会在 Python 3.9、3.11 和 3.12 上运行测试、生成覆盖率报告、执行 Ruff 和编译检查，并在 Python 3.12 上验证 PyInstaller 构建。覆盖率当前仅报告，不设置全局阈值。

正式 Windows EXE 使用 `douyin-monitor.spec` 构建。发布前应同时验证 GUI 双击启动、命令行参数、版本输出和关键监控流程。

## 参与开发

欢迎提交 Issue 或 Pull Request。修改代码后，请至少运行测试和 Ruff 检查，并避免提交以下内容：

- 真实 `config.json` 和推送密钥
- 日志、调试响应和崩溃转储
- `build/`、`dist/` 等构建产物
- 含本机绝对路径的临时文件

## 致谢

项目使用或参考了以下开源项目：

| 项目 | 用途 |
|------|------|
| [DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder) | 签名算法分析参考 |
| [requests](https://github.com/psf/requests) | HTTP 客户端 |
| [PyInstaller](https://github.com/pyinstaller/pyinstaller) | Windows 可执行文件构建 |
| [pystray](https://github.com/moses-palmer/pystray) | Windows 任务栏托盘 |
| [Pillow](https://github.com/python-pillow/Pillow) | 应用图标与界面控件绘制 |
| [Server酱 Max](https://max.ft07.com) | 手机消息推送服务，兼容 Server酱³ |

第三方依赖的许可证说明见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)。
