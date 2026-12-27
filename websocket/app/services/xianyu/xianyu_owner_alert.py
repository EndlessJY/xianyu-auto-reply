"""闲鱼客服 → 主人飞书提醒（本地补丁，非上游文件）。

设计约束：
- 绝不阻塞、绝不抛异常：只 fork 一个后台进程调用配置的通知脚本（XIANYU_ALERT_HUB_BIN），失败只记日志。
- 同一会话 + 同一原因在 DEDUP_TTL 秒内只推一次，避免刷屏。
- 摘要只写会话 ID / 商品 ID / 原因，不写买家原文、昵称或任何凭据。
- 测试：设置环境变量 XIANYU_ALERT_DRY_RUN=1 走 --dry-run；或替换 _spawn 做 mock。
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from pathlib import Path
from typing import List

from loguru import logger

from app.services.xianyu.ops_config import STATE_DIR, load_ops_runtime_config

_OPS_CFG = load_ops_runtime_config()
FEISHU_HUB = os.path.expanduser(
    os.environ.get("XIANYU_ALERT_HUB_BIN")
    or str(_OPS_CFG.get("alert_hub_bin") or "")
)
ALERT_BOT = os.environ.get("XIANYU_ALERT_BOT") or str(_OPS_CFG.get("alert_bot") or "ops")
ALERT_CHANNEL = os.environ.get("XIANYU_ALERT_CHANNEL") or str(_OPS_CFG.get("alert_channel") or "default")
DEDUP_FILE = Path(os.environ.get(
    "XIANYU_ALERT_DEDUP_FILE",
    str(STATE_DIR / "xianyu_alert_dedup.json"),
))
DEDUP_TTL = 6 * 3600

# 需要主人知道的跳过原因（其余如 self_message/system_message/duplicate_message/
# auto_delivery_trigger/已确认他人商品 item_not_belong/人工接管暂停 属正常静默）
ALERT_SKIP_REASONS = {
    "no_rule_matched": "买家消息未匹配到任何回复（AI 未生成回复）",
    "skip_reply_filter": "消息命中过滤词被跳过",
    "muted_chat": "会话在静默名单内被跳过",
    "reply_cancelled": "回复过程被取消",
    "item_ownership_error": "商品归属查询异常，已跳过自动回复",
}


def _spawn(cmd: List[str]) -> None:
    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def _dedup_hit(key: str, ttl: int) -> bool:
    """返回 True 表示 ttl 内已推过（本次应跳过）；否则登记并返回 False。"""
    DEDUP_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock = DEDUP_FILE.with_suffix(".lock")
    with open(lock, "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            data = {}
            if DEDUP_FILE.exists():
                try:
                    data = json.loads(DEDUP_FILE.read_text(encoding="utf-8")) or {}
                except Exception:
                    data = {}
            now = time.time()
            data = {k: v for k, v in data.items() if now - float(v) < 7 * 86400}
            last = data.get(key)
            if last is not None and now - float(last) < ttl:
                return True
            data[key] = now
            tmp = DEDUP_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, DEDUP_FILE)
            return False
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def notify_owner(
    title: str,
    reason: str,
    chat_id: str = "",
    item_id: str = "",
    dedup_reason: str = "",
    level: str = "p1",
    ttl: int = DEDUP_TTL,
) -> bool:
    """推一张飞书提醒卡。返回是否真的发起了推送（去重/异常返回 False）。"""
    try:
        key = f"{chat_id or '-'}:{dedup_reason or title}"
        if _dedup_hit(key, ttl):
            logger.info(f"[主人提醒] 去重跳过: {key}")
            return False
        lines = []
        if chat_id:
            lines.append(f"- 会话 ID：{chat_id}")
        if item_id:
            lines.append(f"- 商品 ID：{item_id}")
        lines.append(f"- 原因：{reason}")
        if not FEISHU_HUB or not Path(FEISHU_HUB).exists():
            logger.info(f"[主人提醒] 未配置提醒脚本，跳过推送: {title} ({key})")
            return False
        cmd = [
            "python3", FEISHU_HUB, "notify",
            "--level", level,
            "--bot", ALERT_BOT,
            "--channel", ALERT_CHANNEL,
            "--title", title,
            "--summary", "\n".join(lines),
        ]
        if os.environ.get("XIANYU_ALERT_DRY_RUN") == "1":
            cmd.append("--dry-run")
        _spawn(cmd)
        logger.info(f"[主人提醒] 已发起飞书推送: {title} ({key})")
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[主人提醒] 飞书推送发起失败（不影响回复）: {type(e).__name__}: {e}")
        return False
