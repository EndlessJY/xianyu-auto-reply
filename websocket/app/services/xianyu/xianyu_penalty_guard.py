"""闲鱼官方处罚通知 → 立即停发 + 飞书提醒（本地补丁，非上游文件）。

处罚通知是「工作台通知」卡片（sessionType=53、bizTag.sourceMark=hermesXRealtime），
走 message_handler 的卡片分支，不经过 auto_reply_chat，所以在 message_handler 去重后调用。
只认官方来源：普通买家发送同样的文字不会触发停发。
绝不抛异常，不影响消息处理与自动回复。
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
from pathlib import Path
from typing import Optional

from loguru import logger

from app.services.xianyu.ops_config import OPS_ROOT
from app.services.xianyu.xianyu_owner_alert import notify_owner
from common.utils.xianyu_official_accounts import is_xianyu_system_notification_user

PAUSE_MODULE = Path(
    os.environ.get("XIANYU_PAUSE_MODULE")
    or (OPS_ROOT / "xianyu_publish_pause.py")
)
PENALTY_RE = re.compile(r"宝贝违规处罚|账号违规处罚|发布权限被限制|限制发布|违规处理\s*·\s*处罚")


def _json(value) -> dict:
    try:
        data = json.loads(value) if isinstance(value, str) and value else value
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def detect_penalty(message: dict) -> Optional[dict]:
    """命中官方处罚通知时返回 {title, time}，否则 None。"""
    if not isinstance(message, dict):
        return None
    inner = message.get("1") if isinstance(message.get("1"), dict) else {}
    meta = inner.get("10") if isinstance(inner.get("10"), dict) else message.get("4")
    if not isinstance(meta, dict):
        return None
    official = (
        str(meta.get("sessionType") or "") == "53"
        or str(_json(meta.get("bizTag")).get("sourceMark") or "").startswith("hermes")
        or is_xianyu_system_notification_user(meta.get("senderUserId"))
    )
    if not official:
        return None

    body = inner.get("6") if isinstance(inner.get("6"), dict) else {}
    body = body.get("3") if isinstance(body.get("3"), dict) else {}
    card = _json(body.get("5"))
    for key in ("dxCard", "item", "main", "exContent"):
        card = card.get(key) if isinstance(card.get(key), dict) else {}
    title = str(card.get("title") or "")
    fields = [title, card.get("tag"), card.get("content"), meta.get("reminderContent"), body.get("2")]
    text = "\n".join(str(f) for f in fields if f)
    hit = PENALTY_RE.search(text)
    if not hit:
        return None
    return {"title": title or hit.group(0), "time": str(card.get("timeString") or "")}


def _pause_module():
    spec = importlib.util.spec_from_file_location("xianyu_publish_pause", PAUSE_MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def handle_penalty_notice(cookie_id: str, message: dict) -> bool:
    """处罚通知则先落停发锁、再提醒主人。返回是否为处罚通知。"""
    try:
        info = detect_penalty(message)
        if not info:
            return False
        what = f"{info['title']}（{info['time'] or '时间未知'}）"
        pp = None
        try:
            pp = _pause_module()
            newly = pp.pause(f"收到闲鱼官方通知：{what}", "websocket_penalty_notice")
            status = "已自动停止发布，未经你批准不会恢复" if newly else "自动发布此前已停止，继续保持停发"
        except Exception as e:  # noqa: BLE001
            logger.error(f"【{cookie_id}】处罚通知停发锁写入失败: {type(e).__name__}: {e}")
            status = "⚠️ 自动停发失败，请立即人工停用发布任务"
        logger.warning(f"【{cookie_id}】[处罚通知] {what} -> {status}")
        sent = notify_owner(
            title="🔴 闲鱼收到官方处罚通知",
            reason=f"{what}。{status}",
            dedup_reason=f"penalty:{info['title']}",
        )
        if sent and pp:
            pp.mark_notified()
        return True
    except Exception as e:  # noqa: BLE001
        logger.error(f"【{cookie_id}】处罚通知处理异常: {type(e).__name__}: {e}")
        return False
