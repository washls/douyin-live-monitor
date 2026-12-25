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

命令行持续监控时，输入 `q` 并回车或按 `Ctrl+C` 可以停止全部任务。指定主播停止功能目前在 GUI 中提供。

`--once` 检测结束后直接退出，不等待按键。未配置主播、没有已启用的主播或任一启用主播未取得结果时，退出码非零。

给 EXE 传入上述参数时会进入命令行模式。下面使用当前源码构建的文件名，运行正式版时请换成实际下载的文件名。

```powershell
Start-Process -FilePath .\douyin-monitor-v1.9.4.exe -ArgumentList '--once' -NoNewWindow -Wait
Start-Process -FilePath .\douyin-monitor-v1.9.4.exe -ArgumentList '--list-streamers' -NoNewWindow -Wait
```

正式 EXE 使用 Windows GUI 子系统，PowerShell 直接执行时不会自动等待。使用上面的 `Start-Process` 写法可以让命令行输出留在当前终端，并等待任务结束后再返回提示符。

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
