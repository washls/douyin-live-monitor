#!/usr/bin/env python3
"""
Live Monitor with multi-channel notifications including ServerChan Max and SC3.

Usage:
    python monitor.py                  # Run with config.json
    python monitor.py --once           # Single check
    python monitor.py --config my.json # Custom config
"""

import argparse
import json
import logging
import signal
import sys
import time
from pathlib import Path
from typing import Dict, Any

from douyin_monitor.douyin_client import DouyinClient as DouyinClient
from douyin_monitor.runtime import safe_print as _safe_print
from douyin_monitor.platform_clients import create_platform_client, infer_platform, platform_name
from douyin_monitor.monitor_service import (
    LiveStatusUnknownError as LiveStatusUnknownError,
    MonitorCheckCancelled as MonitorCheckCancelled,
    MonitorService as MonitorService,
)
from douyin_monitor.monitor_state import MonitorState as MonitorState
from douyin_monitor.monitor_types import (
    StreamerStatus as StreamerStatus, WorkerPreparation as WorkerPreparation,
)
from douyin_monitor.monitor_errors import ProfileLinkError as ProfileLinkError, retry_delay
from douyin_monitor.notifier import MultiChannelNotifier as MultiChannelNotifier, ServerChanNotifier
from douyin_monitor.worker import (
    DouyinLiveMonitor as DouyinLiveMonitor,
    MonitorConfigurationError as MonitorConfigurationError,
)
from douyin_monitor.push_config import (
    CHANNEL_TYPES, channel_issues, has_push_targets, normalize_push_config, selected_channels,
)
from douyin_monitor.serverchan import input_config, needs_legacy_uid, parse_target
from douyin_monitor.streamer_config import (
    DOUYIN_SHARE_MODES,
    add_streamer,
    enabled_streamers,
    remove_streamer,
    save_config_atomic,
    set_streamer_enabled,
    validate_douyin_live_category,
    validate_douyin_share_mode,
    validate_streamer_url,
)
from douyin_monitor import config_loader, runtime
from douyin_monitor.config_loader import _default_config as _default_config
from douyin_monitor.runtime import (
    APP_VERSION, BASE_DIR as BASE_DIR, DEFAULT_CONFIG, LOG_FILE, STATE_FILE,
    _get_runtime_dir as _get_runtime_dir,
    _configure_console_output as _configure_console_output,
    log_file_unavailable as log_file_unavailable,
)

logger = logging.getLogger("douyin_monitor")


def setup_logging(verbose: bool = False) -> logging.Logger:
    return runtime.setup_logging(verbose=verbose, log_file=LOG_FILE)


def _echo(level: int, msg: str) -> None:
    logger.log(level, msg)


def load_config(config_path: Path, *, persist_migration: bool = True) -> Dict[str, Any]:
    """Preserve overrides used by legacy scripts without coupling the package to this CLI."""
    return config_loader.load_config(
        config_path, persist_migration=persist_migration,
        default_config=DEFAULT_CONFIG, read_legacy=load_monitor_state,
    )


def _create_notifier(config: Dict[str, Any]) -> ServerChanNotifier:
    """Compatibility wrapper for the public application assembly helper."""
    from douyin_monitor.application import create_notifier

    return create_notifier(config)


def is_serverchan_configured(config: Dict[str, Any]) -> bool:
    """Check if Server酱 is properly configured."""
    try:
        return any(item["type"] == "serverchan" and parse_target(**item["config"]).can_send
                   for item in normalize_push_config(config, allow_conflicts=True)["channels"])
    except ValueError:
        return False


def prompt_serverchan_config(config_path: Path, config: Dict[str, Any]) -> Dict[str, Any]:
    """Compatibility prompt for callers configuring a single ServerChan destination."""
    from getpass import getpass

    _safe_print("Server酱 Max 推送配置（兼容旧版）")
    _safe_print("在 https://max.ft07.com 复制 SendKey，旧版可到 https://max.ft07.com/mo3 开启接管。")

    while True:
        try:
            value = getpass("请粘贴 SendKey 或完整推送链接，直接回车跳过：").strip()
            if not value:
                break
            uid = input("请输入旧版 UID：") if needs_legacy_uid(value) else ""
            settings = input_config(value, uid)
        except (EOFError, KeyboardInterrupt):
            _safe_print("\n已取消，跳过推送配置")
            break
        except ValueError as exc:
            _safe_print(exc)
        else:
            if "channels" in config:
                config["channels"].append({
                    "id": "legacy_serverchan", "type": "serverchan", "name": "Server酱",
                    "config": settings,
                })
            else:
                config.update(push_url=settings["push_url"], sendkey=settings["sendkey"], push_uid=settings["uid"])
            try:
                save_config_atomic(config_path, config)
                _safe_print("Server酱配置已保存")
            except OSError as e:
                logger.warning(f"保存配置失败: {e}")
            break

    return config


def load_monitor_state() -> Dict[str, Any]:
    return config_loader.load_monitor_state(STATE_FILE)


def save_monitor_state(target_url: str, nickname: str = "") -> None:
    config_loader.save_monitor_state(target_url, nickname, state_file=STATE_FILE)


# ===== Interactive Target URL Prompt =====


def prompt_target_url(*, use_previous: bool = True) -> str:
    """
    Prompt the user to choose which streamer to monitor.

    On first run: asks for the streamer's profile link.
    On subsequent runs: shows the previous streamer and asks
    whether to continue or switch to a new one.

    Returns:
        The target URL to monitor.
    """
    prev_state = load_monitor_state() if use_previous else {}
    prev_url = prev_state.get("target_url", "")
    prev_nick = prev_state.get("nickname", "")
    prev_time = prev_state.get("last_monitored_at", "")

    _safe_print()
    _safe_print("=" * 50)
    _safe_print(f"         Douyin Live Monitor  v{APP_VERSION}")
    _safe_print("=" * 50)
    _safe_print()

    if prev_url:
        # Previous streamer exists — ask to continue or switch
        _safe_print("📌 上次监控的主播:")
        if prev_nick:
            _safe_print(f"   昵称: {prev_nick}")
        _safe_print(f"   链接: {prev_url}")
        if prev_time:
            _safe_print(f"   上次监控时间: {prev_time}")
        _safe_print()
        _safe_print("是否继续监控该主播？")
        _safe_print("  [Y] 是，继续监控")
        _safe_print("  [N] 否，切换新主播")
        _safe_print("  [Q] 退出")
        _safe_print()

        while True:
            try:
                choice = input("请输入选择 (Y/N/Q): ").strip().upper()
            except (EOFError, KeyboardInterrupt):
                _safe_print("\n已取消")
                sys.exit(0)

            if choice in ("Y", "YES"):
                _safe_print(f"\n✅ 继续监控: {prev_nick or prev_url}")
                _safe_print()
                return prev_url
            elif choice in ("N", "NO"):
                _safe_print("\n🔄 准备切换新主播...")
                _safe_print()
                break  # Fall through to new URL prompt
            elif choice in ("Q", "QUIT", "EXIT"):
                _safe_print("\n👋 已退出")
                sys.exit(0)
            else:
                _safe_print("❌ 无效输入，请输入 Y (继续) / N (切换) / Q (退出)")

    # Prompt for new target URL
    _safe_print("请粘贴要监控的主播主页链接:")
    _safe_print("示例: https://v.douyin.com/xxxxx/")
    _safe_print("       https://www.douyin.com/user/xxxxx")
    _safe_print()

    while True:
        try:
            url = input("链接: ").strip()
        except (EOFError, KeyboardInterrupt):
            _safe_print("\n已取消")
            sys.exit(0)

        if not url:
            _safe_print("❌ 链接不能为空，请重新输入")
            continue

        # Clean the input: extract just the URL portion
        # Users often paste raw share text like:
        #   "https://v.douyin.com/xxxxx/ 3@1.com :4pm"
        # where the trailing text is a Douyin copy-paste artifact.
        # Split on whitespace and find the first http(s) token.
        tokens = url.split()
        url = ""
        for token in tokens:
            if token.startswith("http://") or token.startswith("https://"):
                url = token
                break
        if not url:
            # Fallback: take the first token if none starts with http
            url = tokens[0] if tokens else ""

        try:
            url = validate_streamer_url(url)
        except ValueError as exc:
            _safe_print(f"⚠️  {exc}，请确认后重新输入")
            continue

        _safe_print(f"\n✅ 已设置监控目标: {url}")
        _safe_print()
        return url


# ===== CLI Entry Point =====


def _load_streamer_entries(
    config_path: Path, config: Dict[str, Any]
) -> list[Dict[str, Any]]:
    """Compatibility wrapper for the public application assembly helper."""
    from douyin_monitor.application import load_streamer_entries

    return load_streamer_entries(config_path, config, load_monitor_state())


def _print_streamers(entries: list[Dict[str, Any]]) -> None:
    """Print the configured streamer list without exposing push secrets."""
    if not entries:
        _safe_print("尚未配置主播。")
        return
    _safe_print(f"已配置 {len(entries)} 个主播:")
    for entry in entries:
        status = "启用" if entry.get("enabled", True) else "停用"
        label = entry.get("label") or "未命名"
        _safe_print(f"  [{status}] [{platform_name(entry.get('platform', 'douyin'))}] {entry['id']}  {label}  {entry['url']}")


def _confirm_remove(entry: Dict[str, Any], assume_yes: bool) -> bool:
    """Require confirmation before deleting a configured streamer."""
    if assume_yes:
        return True
    stdin = getattr(sys, "stdin", None)
    if stdin is None or not hasattr(stdin, "isatty") or not stdin.isatty():
        raise ValueError("非交互环境删除主播时必须同时使用 --yes")
    label = entry.get("label") or entry["url"]
    try:
        answer = input(
            f"确认删除主播 {label} ({entry['id']})？[y/N]: "
        ).strip().lower()
    except (EOFError, KeyboardInterrupt) as exc:
        raise ValueError("无法读取确认输入，请同时使用 --yes") from exc
    return answer in {"y", "yes"}


def _handle_streamer_command(
    args: argparse.Namespace,
    config_path: Path,
    config: Dict[str, Any],
    entries: list[Dict[str, Any]],
) -> bool:
    """Handle one configuration-only CLI command and report completion."""
    if args.list_streamers:
        _print_streamers(entries)
        return True

    if args.add_streamer:
        entry = add_streamer(config, args.add_streamer, label=args.label or "",
                             douyin_live_category=args.douyin_live_category,
                             douyin_share_mode=args.douyin_share_mode)
        save_config_atomic(config_path, config)
        _safe_print(f"已添加主播: {entry['id']}  {entry['url']}")
        return True

    if args.remove_streamer:
        entry = next(
            (
                item
                for item in entries
                if item["id"] == args.remove_streamer.strip()
            ),
            None,
        )
        if entry is None:
            raise ValueError(f"未找到主播 ID: {args.remove_streamer}")
        if not _confirm_remove(entry, args.yes):
            _safe_print("已取消删除。")
            return True
        removed = remove_streamer(config, args.remove_streamer)
        save_config_atomic(config_path, config)
        _safe_print(f"已删除主播: {removed['id']}  {removed['url']}")
        return True

    if args.enable_streamer:
        entry = set_streamer_enabled(config, args.enable_streamer, True)
        save_config_atomic(config_path, config)
        _safe_print(f"已启用主播: {entry['id']}  {entry['url']}")
        return True

    if args.disable_streamer:
        entry = set_streamer_enabled(config, args.disable_streamer, False)
        save_config_atomic(config_path, config)
        _safe_print(f"已停用主播: {entry['id']}  {entry['url']}")
        return True

    return False


def _print_once_results(
    entries: list[Dict[str, Any]], results: Dict[str, Dict[str, Any]]
) -> None:
    """Print one detailed result block per successfully checked streamer."""
    by_id = {entry["id"]: entry for entry in entries}
    for streamer_id, result in results.items():
        entry = by_id.get(streamer_id, {})
        _safe_print("\n" + "=" * 48)
        _safe_print(f"主播 ID: {streamer_id}")
        _safe_print(f"  平台: {platform_name(entry.get('platform', 'douyin'))}")
        _safe_print(
            f"  博主: {result.get('nickname') or entry.get('label') or '未知'}"
        )
        _safe_print(
            f"  直播中: {'是 [LIVE]' if result.get('is_live') else '否 [OFFLINE]'}"
        )
        _safe_print(f"  房间 ID: {result.get('room_id', 'N/A')}")
        _safe_print(f"  标题: {result.get('title', 'N/A')}")
        _safe_print(f"  检测方法: {result.get('method', 'N/A')}")
        _safe_print(f"  观看链接: {result.get('live_url', '')}")
        _safe_print(f"  尝试方法: {result.get('methods_tried', 'N/A')}")
    if results:
        _safe_print("=" * 48)


def _diagnose_douyin(url: str, observe_minutes: int = 0) -> None:
    """Read-only diagnostics. Never load monitoring settings, disk cache or notifiers."""
    adapter = create_platform_client("douyin", debug=False)
    try:
        target = adapter.resolve(url)
        started = time.monotonic()
        deadline = started + observe_minutes * 60
        failures = 0
        while True:
            sample = time.monotonic()
            result = adapter.client.check_live(sec_uid=target["target_id"], diagnose=not observe_minutes)
            status = ("unknown" if result.get("indeterminate") or result.get("error")
                      else "live" if result["is_live"] else "offline")
            output = {"status": status, "sources": result["source_diagnostics"]}
            if observe_minutes:
                output.update(elapsed=round(sample - started, 2),
                              ms=round((time.monotonic() - sample) * 1000),
                              conflict=result.get("conflict", False))
            _safe_print(json.dumps(output))
            if not observe_minutes:
                break
            if sys.stdout:
                sys.stdout.flush()
            failures = failures + 1 if status == "unknown" else 0
            delay = retry_delay("douyin", result.get("error_kind", ""), failures, 10) if failures else 10
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(remaining, max(delay, result.get("cooldown", 0))))
            if time.monotonic() >= deadline:
                break
    except Exception as exc:
        _safe_print(json.dumps({"status": "unknown", "error": type(exc).__name__}))
        raise SystemExit(2) from None
    finally:
        adapter.close()


def main():
    from douyin_monitor.application import (
        create_monitor_service,
        create_notifier,
        load_streamer_entries,
    )
    from douyin_monitor.windows_integration import WindowsInstanceGuard

    # argparse can write and exit before setup_logging(), including on a redirected pipe.
    _configure_console_output(sys.stdout)
    _configure_console_output(sys.stderr)
    parser = argparse.ArgumentParser(
        description="直播监听器 - 多平台开播监控与多渠道推送通知",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python monitor.py                    # 持续监控 (使用 config.json)
  python monitor.py --once             # 单次检测
  python monitor.py --config my.json   # 使用自定义配置
  python monitor.py --test             # 测试当前推送范围
  python monitor.py --test-channel ID  # 测试指定推送渠道
  python monitor.py --list-channels    # 查看推送渠道
  python monitor.py --list-streamers   # 查看主播列表
  python monitor.py --add-streamer URL # 添加主播
        """,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"douyin-live-monitor v{APP_VERSION}",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=str(DEFAULT_CONFIG),
        help=f"配置文件路径 (默认: {DEFAULT_CONFIG})",
    )
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument(
        "--once",
        action="store_true",
        help="对全部已启用主播执行一次检测后退出",
    )
    operation.add_argument(
        "--test",
        action="store_true",
        help="测试当前推送范围后退出",
    )
    operation.add_argument("--diagnose-douyin", metavar="URL", help="只读诊断抖音七路状态，不加载配置或推送")
    operation.add_argument("--test-channel", metavar="ID", help="测试指定推送渠道后退出")
    operation.add_argument("--list-channels", action="store_true", help="列出推送渠道和选用状态后退出")
    operation.add_argument(
        "--list-streamers",
        action="store_true",
        help="列出全部主播后退出",
    )
    operation.add_argument(
        "--add-streamer",
        metavar="URL",
        help="添加一个主播后退出",
    )
    operation.add_argument(
        "--remove-streamer",
        metavar="ID",
        help="按完整 ID 删除一个主播后退出",
    )
    operation.add_argument(
        "--enable-streamer",
        metavar="ID",
        help="按完整 ID 启用一个主播后退出",
    )
    operation.add_argument(
        "--disable-streamer",
        metavar="ID",
        help="按完整 ID 停用一个主播后退出",
    )
    parser.add_argument("--observe-minutes", type=int, metavar="N",
                        help="配合 --diagnose-douyin 限时观察日常双路检测（1 至 30 分钟）")
    parser.add_argument(
        "--label",
        help="配合 --add-streamer 保存显示名称",
    )
    parser.add_argument(
        "--douyin-live-category", metavar="URL",
        help="配合 --add-streamer 保存抖音直播分类直链，填写分类不会自动启用分享页检测",
    )
    parser.add_argument(
        "--douyin-share-mode", choices=DOUYIN_SHARE_MODES,
        help="配合 --add-streamer 设置该抖音主播的分享页检测模式，off 关闭（默认），observe 仅观察，recover 辅助恢复",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="确认非交互式删除操作",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="详细日志输出",
    )
    parser.add_argument(
        "--debug", "-d",
        action="store_true",
        help="调试模式 - 保存原始API响应到 debug_dumps/ 目录",
    )
    parser.add_argument(
        "--quiet", "-q",
        action="store_true",
        help="静默模式 (仅错误输出)",
    )

    try:
        args = parser.parse_args()
    finally:
        # argparse writes --version and --help before the logger exists.
        runtime.flush_console(sys.stdout)
        runtime.flush_console(sys.stderr)
    setup_logging()
    for name in ("config", "test_channel", "add_streamer", "remove_streamer",
                 "enable_streamer", "disable_streamer", "diagnose_douyin", "douyin_live_category"):
        value = getattr(args, name)
        if value is not None and not value.strip():
            parser.error(f"--{name.replace('_', '-')} 的值不能为空")
    if args.label and not args.add_streamer:
        parser.error("--label 只能与 --add-streamer 一起使用")
    for option, value, validate in (
        ("--douyin-live-category", args.douyin_live_category, validate_douyin_live_category),
        ("--douyin-share-mode", args.douyin_share_mode, validate_douyin_share_mode),
    ):
        if value is None:
            continue
        if not args.add_streamer:
            parser.error(f"{option} 只能与 --add-streamer 一起使用")
        try:
            validate(value, infer_platform(args.add_streamer))
        except ValueError as exc:
            parser.error(str(exc))
    if args.yes and not args.remove_streamer:
        parser.error("--yes 只能与 --remove-streamer 一起使用")

    if args.observe_minutes is not None and (not args.diagnose_douyin or not 1 <= args.observe_minutes <= 30):
        parser.error("--observe-minutes 需配合 --diagnose-douyin，范围为 1 至 30 分钟")
    if args.diagnose_douyin is not None:
        return _diagnose_douyin(args.diagnose_douyin, args.observe_minutes or 0)

    # Reconfigure console level for --verbose / --quiet
    if args.verbose:
        for h in logging.getLogger().handlers:
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
                h.setLevel(logging.DEBUG)
    elif args.quiet:
        for h in logging.getLogger().handlers:
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
                h.setLevel(logging.ERROR)

    config_path = Path(args.config)
    non_monitor_operation = bool(
        args.test
        or args.test_channel
        or args.list_channels
        or args.list_streamers
        or args.add_streamer
        or args.remove_streamer
        or args.enable_streamer
        or args.disable_streamer
    )
    instance_guard = None
    if not non_monitor_operation:
        try:
            instance_guard = WindowsInstanceGuard.acquire_monitor()
        except OSError as exc:
            logger.error(f"无法创建单实例锁: {exc}")
            sys.exit(3)
        if instance_guard is None:
            logger.error("已有监控实例正在运行，请先停止现有实例")
            sys.exit(3)

    try:
        if args.test or args.test_channel or args.list_channels:
            try:
                config = load_config(config_path, persist_migration=False)
                push = normalize_push_config(config, allow_conflicts=True)
                if args.list_channels:
                    selected = set(push["selected_channel_ids"])
                    for channel in push["channels"]:
                        active = push["push_mode"] == "all" or channel["id"] in selected
                        _safe_print(f"{channel['id']}  {channel['name']}  {CHANNEL_TYPES[channel['type']]}  {'选用' if active else '未选用'}")
                    return
                if args.test_channel:
                    if not any(item["id"] == args.test_channel for item in push["channels"]):
                        raise ValueError("推送渠道 ID 不存在")
                    push.update(push_mode="selected", selected_channel_ids=[args.test_channel])
                notifier = create_notifier(push)
                try:
                    success = notifier.verify_connection()
                    logger.info("%s", notifier.last_report.summary)
                    if not args.quiet or not success:
                        _safe_print(notifier.last_report.summary)
                finally:
                    notifier.close()
                if not success:
                    sys.exit(1)
                return
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                logger.error("推送配置处理失败: %s", exc)
                sys.exit(2)
        try:
            config = load_config(config_path)
            entries = load_streamer_entries(
                config_path, config, {}
            )
            if _handle_streamer_command(args, config_path, config, entries):
                return
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.error(f"配置处理失败: {exc}")
            sys.exit(2)

        if "missing_uid" in channel_issues(selected_channels(config)):
            logger.warning("旧版 Server酱渠道缺少 UID，已跳过该目标。请补齐 UID 或使用完整推送地址。")
        if not has_push_targets(config):
            logger.warning("当前不发送推送，可在推送设置页或配置文件中设置接收渠道")

        if not entries:
            if args.once or sys.stdin is None or not sys.stdin.isatty():
                logger.error("没有配置主播，请先使用 --add-streamer 添加主播")
                sys.exit(1)
            try:
                target_url = prompt_target_url(use_previous=False)
                entry = add_streamer(config, target_url)
                save_config_atomic(config_path, config)
            except (OSError, ValueError) as exc:
                logger.error("无法保存主播: %s", exc)
                sys.exit(2)
            entries = list(config["streamers"])
            _safe_print(f"已保存主播: {entry['id']}  {entry['url']}")

        active_entries = enabled_streamers(entries)
        if not active_entries:
            logger.error(
                "没有已启用的主播，请使用 --enable-streamer ID 启用任务"
            )
            sys.exit(1)

        try:
            service = create_monitor_service(
                config,
                active_entries,
                config_path=config_path,
                debug=args.debug,
                enable_console_stop=True,
                quiet=args.quiet,
            )
        except (TypeError, ValueError) as exc:
            logger.error(f"监控参数无效: {exc}")
            sys.exit(2)

        def signal_handler(sig, frame):
            # A Python signal can interrupt the very lock needed by stop() or logging.
            service.exit_requested = True

        signals = [signal.SIGINT]
        if hasattr(signal, "SIGTERM"):
            signals.append(signal.SIGTERM)
        previous = {sig: signal.getsignal(sig) for sig in signals}
        for sig in signals:
            signal.signal(sig, signal_handler)

        try:
            if args.once:
                logger.info("对全部已启用主播执行单次检测...")
                results = service.check_all_once()
                if not args.quiet:
                    _print_once_results(active_entries, results)
                if len(results) != len(active_entries):
                    sys.exit(1)
            else:
                if not service.run():
                    sys.exit(1)
        except KeyboardInterrupt:
            service.stop()
            logger.info("用户中断")
        except Exception as e:
            service.stop()
            logger.error(f"程序异常: {e}", exc_info=True)
            sys.exit(1)
        finally:
            try:
                service.close()
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
    finally:
        if instance_guard is not None:
            instance_guard.close()


if __name__ == "__main__":
    main()
