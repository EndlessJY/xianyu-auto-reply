"""
AI回复引擎模块

负责AI对话生成、意图识别、议价处理
支持OpenAI兼容API、DashScope、Gemini等多种AI服务

功能：
1. 意图检测（基于关键词的本地检测）
2. AI回复生成（支持OpenAI/DashScope/Gemini）
3. 对话上下文管理
4. 议价次数控制
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from common.db.session import async_session_maker
from common.models.xy_account import XYAccount
from common.models.xy_order import XYOrder
from common.models.ai_chat_message import AIChatMessage
from common.models.auto_reply_message_log import XYAutoReplyMessageLog
from app.services.xianyu.resource_manager import pause_manager
from app.services.xianyu.ops_config import OPS_ROOT, STATE_DIR, load_ops_runtime_config
from app.services.xianyu.xianyu_owner_alert import notify_owner
from common.services.ai_pre_reply_settings import read_ai_pre_reply_settings
from common.services.ai_provider_service import (
    DEFAULT_AI_BASE_URL,
    build_anthropic_url,
    build_gemini_url,
    clean_ai_text,
    get_ai_settings_missing_fields,
    get_ai_provider_name,
    normalize_ai_provider_type,
    normalize_openai_base_url,
    read_ai_enabled,
)


# 买家要求真人 / AI 回复表示要店主确认 / 买家问激活图
HUMAN_REQUEST_BUYER_RE = r"(转人工|人工客服|真人客服|找真人|叫店主|找店主|找老板)"
HUMAN_HANDOFF_REPLY_RE = r"(通知店主|呼叫店主|请店主|转交店主|让店主|稍等我确认|我核实一下)"
GUIDE_IMG_NOUN_RE = r"(指引图|激活图|引导图|指南图)"
GUIDE_IMG_SEND_RE = r"(发给您|发您|重新发|补发|给您发了)"
BUYER_ASKS_GUIDE_RE = r"(哪里有图|没收到图|没看到图|再发.*图|在哪.*注册|怎么激活)"
ISSUED_TRIALS_FILE = str(STATE_DIR / "issued_trials.json")
SOCIAL_OPS_DIR = str(OPS_ROOT)
_DEFAULT_RENEWAL_RULE_TEXT = (
    "续期规则（只在买家问到续期、到期、老账号时才说，严禁笼统承诺“一定顺延/记录一定都在”）："
    "以商品页说明与客服后台配置为准，如有疑问可转交店主人工核实。"
)
RENEWAL_RULE_TEXT = str(
    load_ops_runtime_config().get("renewal_rule_text") or _DEFAULT_RENEWAL_RULE_TEXT
)


class AIReplyEngine:
    """AI回复引擎
    
    负责：
    - 意图检测（本地关键词）
    - AI回复生成（支持OpenAI/DashScope/Gemini）
    - 对话上下文管理
    - 议价次数控制
    """
    
    _instance: Optional["AIReplyEngine"] = None
    
    def __init__(self):
        """初始化AI回复引擎"""
        self._init_default_prompts()
        self._chat_locks: Dict[str, asyncio.Lock] = {}
        self._chat_locks_usage_time: Dict[str, float] = {}  # 锁使用时间记录
        self._chat_locks_lock = asyncio.Lock()
        self._chat_locks_max_size = 10000  # 最大锁数量
        self._chat_locks_expire_time = 7200  # 锁过期时间（2小时）
        logger.info("AI回复引擎初始化完成")
    
    @classmethod
    def get_instance(cls) -> "AIReplyEngine":
        """获取单例实例"""
        if cls._instance is None:
            cls._instance = AIReplyEngine()
        return cls._instance
    
    def _init_default_prompts(self):
        """初始化默认提示词（优先加载本地私有 ops_runtime_config.json，缺失时使用通用脱敏模板）"""
        fallback_prompts = {
            "price": (
                "你是店铺的智能客服助理，用自然简短的口语回复买家咨询。"
                "买家未问价格时不主动报价；询价时按商品在售规格如实回答，严禁编造优惠或发送站外联系方式；"
                "遇到需店主确认的复杂问题可如实说明并转交人工。"
            ),
            "tech": (
                "你是店铺的智能客服助理，负责简洁清晰地解答商品使用与售后常见问题。"
                "严格基于商品说明与上下文回答，严禁编造账号、密码、链接或发送站外联系方式；"
                "无法确认的问题转交店主处理。"
            ),
            "default": (
                "你是店铺的智能客服助理，语气友好简短（每次 1-3 句，不使用 Markdown 列表）。"
                "严格依据商品状态与对话历史回复，严禁编造信息或发送站外联系方式；"
                "买家要求人工服务时如实说明并转交店主。"
            ),
        }
        custom = load_ops_runtime_config().get("default_prompts")
        if isinstance(custom, dict):
            self.default_prompts = {
                key: str(custom.get(key) or val)
                for key, val in fallback_prompts.items()
            }
        else:
            self.default_prompts = fallback_prompts

    def _normalize_text(self, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, list):
            parts: List[str] = []
            for item in value:
                if isinstance(item, str):
                    if item:
                        parts.append(item)
                    continue
                if isinstance(item, dict):
                    text = item.get("text")
                else:
                    text = getattr(item, "text", None)
                if text is not None:
                    parts.append(str(text))
            return "".join(parts).strip()
        return str(value).strip()

    def _shorten_text(self, value: Any, limit: int = 800) -> str:
        text = self._normalize_text(value)
        if len(text) <= limit:
            return text
        return f"{text[:limit]}..."

    def _extract_readable_item_desc(self, value: Any) -> str:
        text = self._normalize_text(value)
        if not text:
            return "暂无商品描述"

        parsed: Any = None
        if isinstance(value, dict):
            parsed = value
        elif text.startswith("{") or text.startswith("["):
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None

        if isinstance(parsed, dict):
            for key in ("description", "desc", "item_description", "itemDesc", "content"):
                desc = self._normalize_text(parsed.get(key))
                if desc and not desc.startswith("{") and not desc.startswith("["):
                    return self._shorten_text(desc)

            detail_params = parsed.get("detail_params")
            if isinstance(detail_params, dict):
                parts = [
                    self._normalize_text(detail_params.get("title")),
                    self._normalize_text(detail_params.get("postInfo")),
                ]
            else:
                parts = [self._normalize_text(parsed.get("title"))]

            readable = "，".join(part for part in parts if part)
            return self._shorten_text(readable) if readable else "暂无商品描述"

        if text.startswith("{") or text.startswith("["):
            return "暂无商品描述"

        return self._shorten_text(text)

    def _build_openai_messages(self, messages: List[Dict]) -> List[Dict]:
        patched_messages = []
        direct_rule = "重要：只输出给买家的最终回复文本，不要输出思考过程、分析过程或解释，回复控制在40字以内。"
        has_system = False
        for msg in messages:
            if msg.get("role") == "system" and not has_system:
                has_system = True
                content = self._normalize_text(msg.get("content"))
                patched_messages.append({**msg, "content": f"{content}\n{direct_rule}" if content else direct_rule})
            else:
                patched_messages.append(msg)
        if not has_system:
            patched_messages.insert(0, {"role": "system", "content": direct_rule})
        return patched_messages

    def _convert_messages_to_text_parts(self, messages: List[Dict]) -> List[Dict]:
        converted_messages = []
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, str):
                converted_messages.append({**msg, "content": [{"type": "text", "text": content}]})
            else:
                converted_messages.append(msg)
        return converted_messages

    async def _create_openai_completion(
        self,
        client: Any,
        settings: Dict,
        messages: List[Dict],
        max_tokens: int,
        temperature: float,
        disable_thinking: bool,
    ) -> Any:
        kwargs: Dict[str, Any] = {
            "model": settings["model_name"],
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if disable_thinking:
            kwargs["extra_body"] = {"enable_thinking": False}
        return await client.chat.completions.create(**kwargs)

    async def _create_openai_completion_with_fallbacks(
        self,
        client: Any,
        settings: Dict,
        messages: List[Dict],
        max_tokens: int,
        temperature: float,
    ) -> Any:
        from openai import BadRequestError

        text_part_messages = self._convert_messages_to_text_parts(messages)
        attempts = [
            ("字符串content+禁用思考", messages, True),
            ("字符串content", messages, False),
            ("数组content+禁用思考", text_part_messages, True),
            ("数组content", text_part_messages, False),
        ]
        last_error: Optional[BadRequestError] = None
        for label, attempt_messages, disable_thinking in attempts:
            try:
                return await self._create_openai_completion(
                    client=client,
                    settings=settings,
                    messages=attempt_messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    disable_thinking=disable_thinking,
                )
            except BadRequestError as exc:
                last_error = exc
                logger.info(f"OpenAI API请求方式被拒绝，尝试下一种方式: {label}, model={settings.get('model_name')}: {exc}")
        if last_error:
            raise last_error
        raise RuntimeError("OpenAI API请求失败")

    async def _get_chat_lock(self, chat_id: str) -> asyncio.Lock:
        """获取指定chat_id的锁"""
        async with self._chat_locks_lock:
            current_time = time.time()
            
            # 定期清理过期的锁（当锁数量超过阈值时）
            if len(self._chat_locks) > self._chat_locks_max_size:
                await self._cleanup_expired_chat_locks(current_time)
            
            if chat_id not in self._chat_locks:
                self._chat_locks[chat_id] = asyncio.Lock()
            
            # 更新使用时间
            self._chat_locks_usage_time[chat_id] = current_time
            return self._chat_locks[chat_id]
    
    async def _cleanup_expired_chat_locks(self, current_time: float = None):
        """清理过期的聊天锁（防止内存泄漏）"""
        if current_time is None:
            current_time = time.time()
        
        expired_keys = [
            chat_id for chat_id, usage_time in self._chat_locks_usage_time.items()
            if current_time - usage_time > self._chat_locks_expire_time
        ]
        
        for chat_id in expired_keys:
            # 只清理未被持有的锁
            lock = self._chat_locks.get(chat_id)
            if lock and not lock.locked():
                self._chat_locks.pop(chat_id, None)
                self._chat_locks_usage_time.pop(chat_id, None)
        
        if expired_keys:
            logger.debug(f"AI回复引擎清理了 {len(expired_keys)} 个过期聊天锁")
    
    async def cleanup_chat_locks(self):
        """公开的清理方法，可在外部定期调用"""
        async with self._chat_locks_lock:
            await self._cleanup_expired_chat_locks()
    
    def detect_intent(self, message: str, cookie_id: str) -> str:
        """检测用户消息意图（基于关键词的本地检测）
        
        Args:
            message: 用户消息
            cookie_id: 账号ID
            
        Returns:
            意图类型: price/tech/default
        """
        try:
            msg_lower = message.lower()
            
            # 价格相关关键词
            price_keywords = [
                "便宜", "优惠", "刀", "降价", "价格", "多少钱",
                "能少", "还能", "最低", "底价", "实诚价", "到100", "能到",
                "包个邮"
            ]
            if any(kw in msg_lower for kw in price_keywords):
                logger.debug(f"【{cookie_id}】本地意图检测: price ({message[:20]}...)")
                return "price"
            
            # 技术相关关键词
            tech_keywords = [
                "怎么用", "参数", "坏了", "故障", "设置", "说明书",
                "功能", "用法", "教程", "驱动"
            ]
            if any(kw in msg_lower for kw in tech_keywords):
                logger.debug(f"【{cookie_id}】本地意图检测: tech ({message[:20]}...)")
                return "tech"
            
            logger.debug(f"【{cookie_id}】本地意图检测: default ({message[:20]}...)")
            return "default"
            
        except Exception as e:
            logger.error(f"【{cookie_id}】本地意图检测失败: {e}")
            return "default"
    
    async def _get_account(self, cookie_id: str, db_session: AsyncSession) -> Optional[XYAccount]:
        """获取账号信息"""
        stmt = select(XYAccount).where(XYAccount.account_id == cookie_id)
        result = await db_session.execute(stmt)
        return result.scalars().first()
    
    def _is_time_in_range(self, start_str: str, end_str: str) -> bool:
        """判断当前北京时间是否在指定范围内"""
        if not start_str or not end_str:
            return True
        try:
            from datetime import datetime, timezone, timedelta, time
            # 获取当前北京时间
            tz_bj = timezone(timedelta(hours=8))
            now_bj = datetime.now(tz_bj)
            current_time = now_bj.time()

            # 解析开始和结束时间
            def parse_time_str(t_str: str) -> time:
                parts = [int(p) for p in t_str.split(":")]
                if len(parts) == 2:
                    return time(parts[0], parts[1])
                elif len(parts) >= 3:
                    return time(parts[0], parts[1], parts[2])
                raise ValueError(f"Invalid time format: {t_str}")

            start_time = parse_time_str(start_str)
            end_time = parse_time_str(end_str)

            if start_time <= end_time:
                return start_time <= current_time <= end_time
            else:
                # 跨天情况 (例如 22:00 到 06:00)
                return current_time >= start_time or current_time <= end_time
        except Exception as e:
            logger.error(f"时间范围解析判断失败: {start_str} - {end_str}, error: {e}")
            return True

    async def is_ai_enabled(self, cookie_id: str, db_session: AsyncSession) -> bool:
        """检查指定账号是否启用AI回复（同时检查API Key是否配置及时间范围）"""
        try:
            account = await self._get_account(cookie_id, db_session)
            if not account:
                return False
            
            # 从账号的 metadata_json 中获取AI设置
            ai_settings = (account.metadata_json or {}).get("ai_reply_settings") or {}
            
            # 检查AI是否启用（兼容历史 enabled 字段）
            settings = self._extract_ai_settings(ai_settings)
            if not settings.get("ai_enabled"):
                return False
            
            missing_fields = get_ai_settings_missing_fields(settings)
            if missing_fields:
                logger.warning(f"【{cookie_id}】AI已启用但配置未填写完整，跳过AI回复: {'、'.join(missing_fields)}")
                return False
            
            # 检查启用时间范围
            start_str = settings.get("ai_time_range_start", "")
            end_str = settings.get("ai_time_range_end", "")
            if not self._is_time_in_range(start_str, end_str):
                logger.info(f"【{cookie_id}】当前时间不在AI启用时间段（{start_str} - {end_str}）内，跳过AI回复")
                return False
            
            return True
        except Exception as e:
            logger.error(f"【{cookie_id}】检查AI启用状态失败: {e}")
            return False
    
    async def get_ai_settings(self, cookie_id: str, db_session: AsyncSession) -> Dict[str, Any]:
        """获取AI回复设置"""
        try:
            account = await self._get_account(cookie_id, db_session)
            if not account:
                return self._get_default_settings()
            
            # 从账号的 metadata_json 中获取AI设置
            ai_settings = (account.metadata_json or {}).get("ai_reply_settings") or {}
            
            if not ai_settings:
                return self._get_default_settings()
            
            return self._extract_ai_settings(ai_settings)
        except Exception as e:
            logger.error(f"【{cookie_id}】获取AI设置失败: {e}")
            return self._get_default_settings()
    
    def _get_default_settings(self) -> Dict[str, Any]:
        """获取默认AI设置"""
        return {
            "ai_enabled": False,
            "provider_type": "openai_compatible",
            "api_key": "",
            "base_url": DEFAULT_AI_BASE_URL,
            "model_name": "qwen-plus",
            "max_bargain_rounds": 3,
            "max_discount_percent": 10,
            "max_discount_amount": 100,
            "custom_prompts": "",
            "ai_time_range_start": "",
            "ai_time_range_end": "",
            "manual_reply_ai_pause_enabled": False,
            "manual_reply_ai_pause_minutes": 10,
            **read_ai_pre_reply_settings({}),
        }

    def _extract_ai_settings(self, ai_settings: Dict[str, Any]) -> Dict[str, Any]:
        payload = self._get_default_settings()
        payload.update({k: v for k, v in (ai_settings or {}).items() if v is not None})
        payload["ai_enabled"] = read_ai_enabled(ai_settings)
        payload["provider_type"] = normalize_ai_provider_type(
            payload.get("provider_type"),
            payload.get("base_url"),
            payload.get("model_name"),
        )
        payload["api_key"] = clean_ai_text(payload.get("api_key"))
        payload["base_url"] = clean_ai_text(payload.get("base_url"))
        payload["model_name"] = clean_ai_text(payload.get("model_name"))
        def _int_or(value: Any, default: int) -> int:
            # 0 是合法配置（全店一口价），不能被 `or` 吞成默认值
            if value is None or value == "":
                return default
            try:
                return int(value)
            except (TypeError, ValueError):
                return default
        payload["max_bargain_rounds"] = _int_or(payload.get("max_bargain_rounds"), 3)
        payload["max_discount_percent"] = _int_or(payload.get("max_discount_percent"), 10)
        payload["max_discount_amount"] = _int_or(payload.get("max_discount_amount"), 100)
        payload["custom_prompts"] = payload.get("custom_prompts") or ""
        payload["ai_time_range_start"] = payload.get("ai_time_range_start") or ""
        payload["ai_time_range_end"] = payload.get("ai_time_range_end") or ""
        payload["manual_reply_ai_pause_enabled"] = bool(
            payload.get("manual_reply_ai_pause_enabled", False)
        )
        payload["manual_reply_ai_pause_minutes"] = max(
            1, min(1440, int(payload.get("manual_reply_ai_pause_minutes", 10) or 10))
        )
        payload.update(read_ai_pre_reply_settings(ai_settings))
        return payload
    
    def _get_api_provider_name(self, settings: Dict) -> str:
        """识别AI服务商名称（用于日志显示）"""
        return get_ai_provider_name(
            settings.get("provider_type"),
            settings.get("base_url"),
            settings.get("model_name"),
        )

    async def _call_openai_api(
        self,
        settings: Dict,
        messages: List[Dict],
        max_tokens: int = 8192,
        temperature: float = 0.5,
    ) -> str:
        """调用OpenAI兼容API"""
        try:
            from openai import AsyncOpenAI
            
            client = AsyncOpenAI(
                api_key=settings["api_key"],
                base_url=normalize_openai_base_url(settings["base_url"]),
            )
            
            request_messages = self._build_openai_messages(messages)
            response = await self._create_openai_completion_with_fallbacks(
                client=client,
                settings=settings,
                messages=request_messages,
                max_tokens=max_tokens,
                temperature=temperature,
            )

            choice = response.choices[0]
            message = choice.message
            reply_text = self._normalize_text(message.content)
            if not reply_text:
                message_keys = []
                try:
                    message_data = message.model_dump()
                    message_keys = [key for key, val in message_data.items() if val]
                except Exception:
                    message_keys = []
                logger.warning(
                    f"OpenAI API返回空内容: finish_reason={getattr(choice, 'finish_reason', None)}, message字段={message_keys}"
                )
                if getattr(choice, "finish_reason", None) == "length":
                    retry_max_tokens = max(max_tokens * 2, 1024)
                    logger.warning(
                        f"OpenAI API输出被截断，使用 max_tokens={retry_max_tokens} 重试一次"
                    )
                    retry_response = await self._create_openai_completion_with_fallbacks(
                        client=client,
                        settings=settings,
                        messages=request_messages,
                        max_tokens=retry_max_tokens,
                        temperature=temperature,
                    )
                    retry_choice = retry_response.choices[0]
                    retry_message = retry_choice.message
                    reply_text = self._normalize_text(retry_message.content)
                    if not reply_text:
                        retry_keys = []
                        try:
                            retry_data = retry_message.model_dump()
                            retry_keys = [key for key, val in retry_data.items() if val]
                        except Exception:
                            retry_keys = []
                        logger.warning(
                            f"OpenAI API重试后仍返回空内容: finish_reason={getattr(retry_choice, 'finish_reason', None)}, message字段={retry_keys}"
                        )
            return reply_text
            
        except Exception as e:
            logger.error(f"OpenAI API调用失败: {e}")
            raise
    
    async def _call_dashscope_api(
        self,
        settings: Dict,
        messages: List[Dict],
        max_tokens: int = 100,
        temperature: float = 0.7,
    ) -> str:
        """调用DashScope API"""
        try:
            base_url = settings["base_url"]
            if "/apps/" in base_url:
                app_id = base_url.split("/apps/")[-1].split("/")[0]
            else:
                raise ValueError("DashScope API URL中未找到app_id")
            
            url = f"https://dashscope.aliyuncs.com/api/v1/apps/{app_id}/completion"
            
            system_content = ""
            user_content = ""
            for msg in messages:
                if msg["role"] == "system":
                    system_content = msg["content"]
                elif msg["role"] == "user":
                    user_content = msg["content"]
            
            if system_content and user_content:
                prompt = f"{system_content}\n\n用户问题：{user_content}\n\n请直接回答用户的问题："
            elif user_content:
                prompt = user_content
            else:
                prompt = "\n".join([f"{msg['role']}: {msg['content']}" for msg in messages])
            
            data = {
                "input": {"prompt": prompt},
                "parameters": {"max_tokens": max_tokens, "temperature": temperature},
                "debug": {},
            }
            headers = {
                "Authorization": f"Bearer {settings['api_key']}",
                "Content-Type": "application/json",
            }
            
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(url, headers=headers, json=data)
                response.raise_for_status()
                result = response.json()
            
            if "output" in result and "text" in result["output"]:
                reply_text = self._normalize_text(result["output"]["text"])
                if not reply_text:
                    logger.warning("DashScope API返回空内容")
                return reply_text
            else:
                raise Exception(f"DashScope API响应格式错误: {result}")
                
        except Exception as e:
            logger.error(f"DashScope API调用失败: {e}")
            raise
    
    async def _call_gemini_api(
        self,
        settings: Dict,
        messages: List[Dict],
        max_tokens: int = 512,
        temperature: float = 0.7,
    ) -> str:
        """调用Gemini API（关闭多余thinking预算防截断并提速至秒回）"""
        try:
            api_key = settings["api_key"]
            model_name = settings["model_name"]
            base_url = settings.get("base_url", "")
            
            url = build_gemini_url(base_url, f"/models/{model_name}:generateContent")
            
            system_instruction = ""
            contents = []
            
            for msg in messages:
                role = msg.get("role")
                content = msg.get("content", "")
                if not content:
                    continue
                if role == "system":
                    system_instruction = content
                elif role == "assistant":
                    contents.append({"role": "model", "parts": [{"text": content}]})
                else:
                    contents.append({"role": "user", "parts": [{"text": content}]})
            
            if not contents:
                raise ValueError("未在消息中找到用户内容")
            
            gen_cfg: Dict[str, Any] = {
                "temperature": temperature,
                "maxOutputTokens": max(int(max_tokens or 512), 512),
            }
            if "2.5" in model_name or "flash-latest" in model_name or "gemini-3" in model_name:
                gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
            
            payload = {
                "contents": contents,
                "generationConfig": gen_cfg,
            }
            
            if system_instruction:
                payload["systemInstruction"] = {
                    "parts": [{"text": system_instruction}]
                }
            
            headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
            
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                result = response.json()
            
            candidates = result.get("candidates") or []
            if not candidates:
                raise ValueError(f"Gemini无candidates返回: {result}")
            parts = (candidates[0].get("content") or {}).get("parts") or []
            reply_text = "".join(
                p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")
            ).strip()
            normalized_reply = self._normalize_text(reply_text)
            if not normalized_reply:
                logger.warning(f"Gemini API返回空内容: finishReason={candidates[0].get('finishReason')}")
            return normalized_reply
            
        except Exception as e:
            logger.error(f"Gemini API调用失败: {e}")
            raise
    
    async def _call_anthropic_api(
        self,
        settings: Dict,
        messages: List[Dict],
        max_tokens: int = 100,
        temperature: float = 0.7,
    ) -> str:
        """调用Anthropic Claude官方API"""
        try:
            api_key = settings["api_key"]
            model_name = settings["model_name"]
            base_url = settings.get("base_url", "")
            
            url = build_anthropic_url(base_url, "/messages")
            
            system_content = ""
            user_messages: List[Dict[str, Any]] = []
            for msg in messages:
                role = msg.get("role")
                content = msg.get("content", "")
                if role == "system":
                    system_content = content
                elif role in ("user", "assistant"):
                    user_messages.append({"role": role, "content": content})
            
            payload: Dict[str, Any] = {
                "model": model_name,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": user_messages or [{"role": "user", "content": ""}],
            }
            if system_content:
                payload["system"] = system_content
            
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
            
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                result = response.json()
            
            content_parts = result.get("content", []) if isinstance(result, dict) else []
            for item in content_parts:
                if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                    reply_text = self._normalize_text(item["text"])
                    if not reply_text:
                        logger.warning("Anthropic API返回空内容")
                    return reply_text
            raise RuntimeError(f"Anthropic API响应格式错误: {result}")
            
        except Exception as e:
            logger.error(f"Anthropic API调用失败: {e}")
            raise

    # 无实质上下文价值的系统提示消息（过滤掉避免干扰AI）
    _NOISY_SYSTEM_MESSAGES = {
        "AI正在帮你回复消息，不错过每笔订单",
        "发来一条消息",
        "发来一条新消息",
        "有蚂蚁森林能量可领",
        "查看商品详情",
        "温馨提醒：商品信息近期有过变更",
    }

    async def _build_enriched_context(
        self,
        chat_id: str,
        cookie_id: str,
        current_message: str,
        fallback_context: List[Dict[str, str]],
        db_session: AsyncSession,
    ) -> tuple[str, str]:
        """结合自动回复总日志表构建完整会话上下文，返回 (对话历史文本, 交易状态说明)"""
        try:
            stmt = (
                select(
                    XYAutoReplyMessageLog.sender_user_id,
                    XYAutoReplyMessageLog.source_message,
                    XYAutoReplyMessageLog.decision_reason,
                    XYAutoReplyMessageLog.reply_strategy,
                    XYAutoReplyMessageLog.reply_text,
                )
                .where(
                    XYAutoReplyMessageLog.chat_id == chat_id,
                    XYAutoReplyMessageLog.account_id == cookie_id,
                )
                .order_by(XYAutoReplyMessageLog.id.desc())
                .limit(30)
            )
            result = await db_session.execute(stmt)
            rows = list(reversed(result.all()))
        except Exception as e:
            logger.warning(f"【{cookie_id}】查询扩展会话日志失败，回退至基础上下文: {e}")
            rows = []

        if not rows:
            lines = [f"{msg['role']}: {msg['content']}" for msg in fallback_context[-10:]]
            return "\n".join(lines), "售前咨询阶段（尚未下单）"

        history_lines: List[str] = []
        has_ordered = False
        has_delivered = False
        pinned_delivery_line: Optional[str] = None

        for sender_user_id, source_msg, decision_reason, reply_strategy, reply_text in rows:
            src = (source_msg or "").strip()
            rep = (reply_text or "").strip()

            if reply_strategy == "auto_delivery" or decision_reason == "auto_delivery":
                has_ordered = True
                has_delivered = True
                summary = self._shorten_text(rep, 160) if rep else "已发送卡券/网盘内容"
                pinned_delivery_line = f"assistant(系统已自动发货): {summary}"
                history_lines.append(pinned_delivery_line)
                continue

            if decision_reason == "self_message":
                if src:
                    history_lines.append(f"assistant(店主本人回复): {self._shorten_text(src, 160)}")
                continue

            if decision_reason in ("system_message", "auto_delivery_trigger"):
                if src and src not in self._NOISY_SYSTEM_MESSAGES:
                    if any(k in src for k in ("拍下", "付款", "发货", "收货")):
                        has_ordered = True
                    if "已发货" in src:
                        has_delivered = True
                    history_lines.append(f"system(交易状态): {src}")
                continue

            # 普通买家消息
            if src:
                history_lines.append(f"user: {self._shorten_text(src, 160)}")
            if rep:
                history_lines.append(f"assistant: {self._shorten_text(rep, 160)}")

        # 追加当前刚收到的买家消息（当前消息在 handle_chat_message 结束时才写入日志表）
        cur = (current_message or "").strip()
        if cur:
            last_user_line = f"user: {self._shorten_text(cur, 160)}"
            if not history_lines or history_lines[-1] != last_user_line:
                history_lines.append(last_user_line)

        if has_delivered:
            trade_status = "买家已付款且系统已完成自动发货（当前为售后阶段，请直接解答问题，切勿再催促买家拍下或购买）"
        elif has_ordered:
            trade_status = "买家已拍下/付款（请勿再催促买家拍下）"
        else:
            trade_status = "售前咨询阶段"

        tail_lines = history_lines[-20:]
        if pinned_delivery_line and pinned_delivery_line not in tail_lines:
            tail_lines = [pinned_delivery_line] + tail_lines

        return "\n".join(tail_lines), trade_status

    async def _build_cross_session_user_memory(
        self,
        user_id: str,
        current_chat_id: str,
        cookie_id: str,
        db_session: AsyncSession,
    ) -> str:
        """构建同买家跨商品用户级记忆（历史订单 + 试用记录 + 本店其他商品历史聊天）。"""
        uid = str(user_id or "").strip()
        if not uid or uid == str(cookie_id):
            return ""

        sections: List[str] = []

        # 1) 历史订单记忆（老客复购/续费/售后秒识别）
        try:
            order_stmt = (
                select(
                    XYOrder.order_no,
                    XYOrder.item_id,
                    XYOrder.spec_value,
                    XYOrder.amount,
                    XYOrder.status,
                    XYOrder.placed_at,
                )
                .where(
                    XYOrder.buyer_id == uid,
                    XYOrder.account_id == cookie_id,
                )
                .order_by(XYOrder.id.desc())
                .limit(5)
            )
            order_rows = (await db_session.execute(order_stmt)).all()
            if order_rows:
                ord_lines = []
                for order_no, o_item_id, spec_val, amount, o_status, placed_at in order_rows:
                    ts = placed_at.strftime("%Y-%m-%d") if placed_at else "未知日期"
                    spec_part = f" 规格:{spec_val}" if spec_val else ""
                    amt_part = f" ¥{amount}" if amount is not None else ""
                    ord_lines.append(f"- {ts} 订单({o_status}){amt_part}{spec_part} 商品:{o_item_id or ''}")
                sections.append("该买家历史订单：\n" + "\n".join(ord_lines))
        except Exception as e:
            logger.warning(f"【{cookie_id}】查询跨会话历史订单记忆失败(user_id={uid}): {e}")

        # 2) 免费试用领取状态（跨商品防重认知）
        try:
            from pathlib import Path
            trial_path = Path(ISSUED_TRIALS_FILE)
            if trial_path.exists():
                trial_data = json.loads(trial_path.read_text(encoding="utf-8"))
                tinfo = (trial_data.get("users") or {}).get(uid)
                if tinfo:
                    sections.append(
                        f"该买家试用记录：已于 {tinfo.get('ts', '近期')} 领过一次 3 天免费试用（限领1次，切勿再承诺重发）。"
                    )
        except Exception as e:
            logger.warning(f"【{cookie_id}】读取试用记忆失败(user_id={uid}): {e}")

        # 3) 本店其他商品的历史聊天记录（解决闲鱼换商品就换 chat_id 导致的失忆）
        try:
            other_chats_stmt = (
                select(XYAutoReplyMessageLog.chat_id)
                .where(
                    XYAutoReplyMessageLog.account_id == cookie_id,
                    XYAutoReplyMessageLog.sender_user_id == uid,
                    XYAutoReplyMessageLog.chat_id != current_chat_id,
                )
                .distinct()
                .limit(10)
            )
            other_chat_ids = [r[0] for r in (await db_session.execute(other_chats_stmt)).all() if r[0]]
            if other_chat_ids:
                cross_stmt = (
                    select(
                        XYAutoReplyMessageLog.item_title,
                        XYAutoReplyMessageLog.source_message,
                        XYAutoReplyMessageLog.decision_reason,
                        XYAutoReplyMessageLog.reply_strategy,
                        XYAutoReplyMessageLog.reply_text,
                        XYAutoReplyMessageLog.created_at,
                    )
                    .where(
                        XYAutoReplyMessageLog.account_id == cookie_id,
                        XYAutoReplyMessageLog.chat_id.in_(other_chat_ids),
                    )
                    .order_by(XYAutoReplyMessageLog.id.desc())
                    .limit(12)
                )
                cross_rows = list(reversed((await db_session.execute(cross_stmt)).all()))
                chat_lines: List[str] = []
                for it_title, src_msg, dec_reason, rep_strat, rep_txt, created_at in cross_rows:
                    tag = f"[{self._shorten_text(it_title or '其他商品', 12)}]"
                    src = (src_msg or "").strip()
                    rep = (rep_txt or "").strip()
                    if rep_strat == "auto_delivery" or dec_reason == "auto_delivery":
                        chat_lines.append(f"{tag} assistant(已自动发货): {self._shorten_text(rep or '已发货', 80)}")
                    elif dec_reason == "self_message" and src:
                        chat_lines.append(f"{tag} assistant(店主回复): {self._shorten_text(src, 100)}")
                    elif dec_reason not in ("system_message", "auto_delivery_trigger"):
                        if src:
                            chat_lines.append(f"{tag} user: {self._shorten_text(src, 100)}")
                        if rep:
                            chat_lines.append(f"{tag} assistant: {self._shorten_text(rep, 100)}")
                if chat_lines:
                    sections.append("该买家在本店其他商品下的近期聊天：\n" + "\n".join(chat_lines[-16:]))
        except Exception as e:
            logger.warning(f"【{cookie_id}】查询跨商品聊天记忆失败(user_id={uid}): {e}")

        return "\n\n".join(sections)

    async def generate_reply(
        self,
        message: str,
        item_info: Dict[str, Any],
        chat_id: str,
        cookie_id: str,
        user_id: str,
        item_id: str,
        db_session: AsyncSession,
        skip_wait: bool = False,
        before_generation: Callable[[Dict[str, Any], Callable[[], bool]], Awaitable[None]] | None = None,
    ) -> Optional[str]:
        """生成AI回复
        
        Args:
            message: 用户消息
            item_info: 商品信息
            chat_id: 聊天ID
            cookie_id: 账号ID
            user_id: 用户ID
            item_id: 商品ID
            db_session: 数据库会话
            skip_wait: 是否跳过等待（默认False）
            before_generation: 模型调用前的可选回调，接收本次设置及人工接管检查方法
            
        Returns:
            AI回复或None
        """
        try:
            # 检查AI是否启用
            if not await self.is_ai_enabled(cookie_id, db_session):
                return None
            
            # 检测意图
            intent = self.detect_intent(message, cookie_id)
            logger.info(f"【{cookie_id}】检测到意图: {intent}")
            
            # 保存用户消息到数据库
            now = datetime.now(timezone.utc)
            user_message = AIChatMessage(
                chat_id=chat_id,
                cookie_id=cookie_id,
                user_id=user_id,
                item_id=item_id,
                role="user",
                content=message,
                intent=intent,
                created_at=now,
            )
            db_session.add(user_message)
            await db_session.commit()
            message_created_at = now
            
            # 等待收集后续消息（如果未跳过）
            if not skip_wait:
                logger.info(f"【{cookie_id}】消息已保存，等待3秒收集后续消息")
                await asyncio.sleep(3)
            
            # 获取chat锁，确保同一对话串行处理
            chat_lock = await self._get_chat_lock(chat_id)
            
            async with chat_lock:
                # 获取最近消息，检查是否有更新的消息
                query_seconds = 6 if skip_wait else 25
                threshold = datetime.now(timezone.utc) - timedelta(seconds=query_seconds)
                
                stmt = (
                    select(AIChatMessage.content, AIChatMessage.created_at)
                    .where(
                        AIChatMessage.chat_id == chat_id,
                        AIChatMessage.cookie_id == cookie_id,
                        AIChatMessage.role == "user",
                        AIChatMessage.created_at >= threshold,
                    )
                    .order_by(AIChatMessage.created_at.asc())
                )
                result = await db_session.execute(stmt)
                recent_messages = result.all()
                
                if recent_messages and len(recent_messages) > 0:
                    latest_message = recent_messages[-1]
                    logger.debug(f"【{cookie_id}】当前消息时间: {message_created_at}, 最新消息时间: {latest_message[1]}, 最新消息内容: {latest_message[0][:20]}")
                    # 只有当最新消息的内容与当前消息不同时才跳过
                    if message_created_at and latest_message[1] != message_created_at and latest_message[0] != message:
                        logger.info(f"【{cookie_id}】检测到有更新的消息，跳过当前消息")
                        return None
                
                # 获取AI设置
                settings = await self.get_ai_settings(cookie_id, db_session)
                if not settings.get("ai_enabled") or not self._is_time_in_range(
                    settings.get("ai_time_range_start", ""), settings.get("ai_time_range_end", "")
                ):
                    return None

                def is_paused() -> bool:
                    return pause_manager.is_chat_paused(chat_id, cookie_id) or (
                        settings.get("manual_reply_ai_pause_enabled", False)
                        and pause_manager.is_ai_reply_paused(cookie_id, user_id, item_id)
                    )

                if is_paused():
                    logger.info(
                        f"【{cookie_id}】AI 回复前检测到人工回复暂停：buyer_id={user_id}, item_id={item_id}"
                    )
                    return None
                
                # 获取对话历史
                context_stmt = (
                    select(AIChatMessage.role, AIChatMessage.content)
                    .where(
                        AIChatMessage.chat_id == chat_id,
                        AIChatMessage.cookie_id == cookie_id,
                    )
                    .order_by(AIChatMessage.created_at.desc())
                    .limit(20)
                )
                context_result = await db_session.execute(context_stmt)
                context_rows = context_result.all()
                context = [{"role": row[0], "content": row[1]} for row in reversed(context_rows)]
                
                # 获取议价次数
                bargain_stmt = (
                    select(func.count())
                    .select_from(AIChatMessage)
                    .where(
                        AIChatMessage.chat_id == chat_id,
                        AIChatMessage.cookie_id == cookie_id,
                        AIChatMessage.intent == "price",
                        AIChatMessage.role == "user",
                    )
                )
                bargain_result = await db_session.execute(bargain_stmt)
                bargain_count = bargain_result.scalar() or 0
                
                # 检查议价轮数限制
                if intent == "price":
                    max_bargain_rounds = settings.get("max_bargain_rounds", 3)
                    if bargain_count >= max_bargain_rounds:
                        logger.info(f"【{cookie_id}】议价次数已达上限 ({bargain_count}/{max_bargain_rounds})")
                        refuse_reply = "抱歉，这个价格已经是最优惠的了，不能再便宜了哦！"
                        
                        # 保存拒绝回复
                        refuse_message = AIChatMessage(
                            chat_id=chat_id,
                            cookie_id=cookie_id,
                            user_id=user_id,
                            item_id=item_id,
                            role="assistant",
                            content=refuse_reply,
                            intent=intent,
                            created_at=datetime.now(timezone.utc),
                        )
                        db_session.add(refuse_message)
                        await db_session.commit()
                        
                        return refuse_reply
                
                # 构建提示词（strict=False 允许字符串内包含粘贴带入的换行等控制字符）
                custom_prompts = settings.get("custom_prompts", "")
                if isinstance(custom_prompts, str) and custom_prompts:
                    try:
                        custom_prompts = json.loads(custom_prompts, strict=False)
                    except Exception as e:
                        logger.warning(f"【{cookie_id}】解析 custom_prompts JSON 失败，回退默认提示词: {e}")
                        custom_prompts = {}
                elif not isinstance(custom_prompts, dict):
                    custom_prompts = {}
                
                system_prompt = custom_prompts.get(
                    intent, self.default_prompts.get(intent, self.default_prompts["default"])
                )
                
                # 构建商品信息
                item_desc, off_sale_block, nothing_on_sale = await self._build_item_context(
                    cookie_id, item_id, item_info, db_session
                )
                
                # 添加商品AI提示词
                ai_prompt = item_info.get('ai_prompt', '')
                if ai_prompt:
                    item_desc += f"\n商品特殊说明: {self._shorten_text(ai_prompt)}"
                
                logger.info(f"[AI回复] 商品信息构建完成: {item_desc}")
                
                # 构建包含系统交易状态、自动发货与店主人工回复的完整对话历史
                context_str, trade_status_desc = await self._build_enriched_context(
                    chat_id=chat_id,
                    cookie_id=cookie_id,
                    current_message=message,
                    fallback_context=context,
                    db_session=db_session,
                )

                # 构建同买家跨商品用户级记忆（订单 + 试用记录 + 本店其他商品近期聊天）
                user_memory_str = await self._build_cross_session_user_memory(
                    user_id=user_id,
                    current_chat_id=chat_id,
                    cookie_id=cookie_id,
                    db_session=db_session,
                )
                user_memory_block = (
                    f"\n【同买家跨商品历史记忆（同一位买家，请衔接上文，切勿重复询问对方在其他商品下已经回答过的设备/网络/需求）】\n{user_memory_str}\n"
                    if user_memory_str
                    else ""
                )
                
                # 构建用户消息
                max_bargain_rounds = settings.get("max_bargain_rounds", 3)
                max_discount_percent = settings.get("max_discount_percent", 10)
                max_discount_amount = settings.get("max_discount_amount", 100)
                
                user_prompt = f"""商品信息：
{item_desc}
{off_sale_block}
当前交易状态：{trade_status_desc}{user_memory_block}

当前商品对话历史：
{context_str}

议价设置：
- 当前议价次数：{bargain_count}
- 最大议价轮数：{max_bargain_rounds}
- 最大优惠百分比：{max_discount_percent}%
- 最大优惠金额：{max_discount_amount}元

用户消息：{message}

请根据以上信息生成回复："""
                
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ]
                
                # 调用AI生成回复
                reply = None
                
                # 检查API Key是否配置（必须是非空字符串）
                api_key = (settings.get("api_key") or "").strip()
                if not api_key:
                    logger.warning(f"【{cookie_id}】API Key未配置，跳过AI调用")
                    return None
                
                # 识别AI服务商
                provider_name = self._get_api_provider_name(settings)
                logger.info(f"【{cookie_id}】AI设置: 服务商={provider_name}, model={settings.get('model_name')}, api_key长度={len(api_key)}")
                
                provider_type = normalize_ai_provider_type(
                    settings.get("provider_type"),
                    settings.get("base_url"),
                    settings.get("model_name"),
                )
                logger.info(f"【{cookie_id}】使用{provider_name} API生成回复 (provider_type={provider_type})")
                if is_paused():
                    return None
                if before_generation is not None and settings.get("ai_pre_reply_enabled"):
                    try:
                        await before_generation(settings, is_paused)
                    except Exception:
                        logger.exception("【{}】AI 生成前确认消息处理异常，继续检查是否生成回复", cookie_id)
                    if is_paused():
                        return None
                if provider_type == "dashscope_app":
                    reply = await self._call_dashscope_api(settings, messages)
                elif provider_type == "gemini":
                    reply = await self._call_gemini_api(settings, messages)
                elif provider_type == "anthropic":
                    reply = await self._call_anthropic_api(settings, messages)
                else:
                    reply = await self._call_openai_api(settings, messages)
                
                if reply:
                    # 二次检测：大模型返回后，若人工已介入暂停，则放弃本次回复
                    if is_paused():
                        logger.info(f"【{cookie_id}】AI回复生成成功，但检测到会话 {chat_id} 已被人工介入暂停，跳过保存和发送")
                        return None

                    # === 铁闸 1：真实 3 天国际线路试用码自动铸造 + 激活指南图（严禁发直连试用、严禁发线路信息） ===
                    import re as _re, subprocess as _sp, json as _json, os as _os, sys as _sys
                    trial_match = _re.search(r"\[\[ISSUE_TRIAL(?::(?:pro|direct))?\]\]", reply)
                    if trial_match:
                        try:
                            trial_script = Path(
                                _os.environ.get("XIANYU_TRIAL_SCRIPT")
                                or (OPS_ROOT / "issue_real_trial.py")
                            )
                            out = _sp.check_output([
                                _sys.executable,
                                str(trial_script),
                                "--scope", "pro",
                                "--chat-id", str(chat_id),
                                "--user-id", str(user_id),
                            ], text=True, timeout=25).strip()
                            res_t = _json.loads(out.splitlines()[-1])
                            if res_t.get("ok") and res_t.get("code"):
                                real_code = res_t["code"]
                                replacement = f"\n【3天免费试用授权码（普通线路）】：{real_code}\n我同时给您发了激活指引图，按图到官网注册登录后在个人中心输入上面授权码就能开通，有问题随时发截图问我！[[SEND_GUIDE_IMG]]"
                                reply = _re.sub(r"\[\[ISSUE_TRIAL(?::(?:pro|direct))?\]\]", replacement, reply).strip()
                            elif res_t.get("reason") == "already_issued":
                                reply = "您之前已经领过一次免费试用授权码啦，直接按激活指引图在官网个人中心输入体验就行" + ("～" if nothing_on_sale else "，测满意了拍正式档位～") + "[[SEND_GUIDE_IMG]]"
                            else:
                                reply = "稍等我一下，马上把试用授权码和激活指引图发给您～"
                        except Exception as te:
                            logger.error(f"【{cookie_id}】真实试用码发放失败: {te}")
                            reply = "稍等我两分钟，马上把试用授权码和激活指引图发给您～"
                            notify_owner(
                                title="⚠️ 闲鱼自动发试用码异常",
                                reason=f"试用码发放失败：{type(te).__name__}，买家在等试用码，请人工跟进",
                                chat_id=chat_id, item_id=item_id, dedup_reason="trial_issue_failed",
                            )

                    # === 铁闸 2：绝对防幻觉 & 防外链 & 防泄露线路信息正则防火墙 ===
                    extra_block_pat = str(
                        load_ops_runtime_config().get("trial_token_block_pattern")
                        or r"(?i)\b(?:test_[a-z0-9]+|vip888)\b"
                    )
                    hallucination_patterns = [
                        r"https?://",
                        r"(?i)\b[a-z0-9][a-z0-9-]{1,30}\.(cc|com|net|org|tv|io|vip|xyz|top|cn|me|app)\b",
                        r"服务器地址\s*[:：]",
                        r"端口\s*(?:填|为|[:：])\s*\d{2,5}",
                        r"密码\s*[:：]\s*[A-Za-z0-9_@#$%^&*-]{3,}",
                        r"账号\s*[:：]\s*(?:test|demo|vip|trial|user)[A-Za-z0-9_-]*",
                        extra_block_pat,
                    ]
                    if any(_re.search(pat, reply) for pat in hallucination_patterns):
                        logger.error(f"【{cookie_id}】触发防幻觉/防外链防火墙，已硬阻断发出: {reply}")
                        notify_owner(
                            title="🛑 闲鱼AI回复触发防外链/防泄露拦截",
                            reason=f"AI 回复命中防外链/线路泄露规则已被替换为安全话术（消息长度 {len(message or '')}）",
                            chat_id=chat_id, item_id=item_id, dedup_reason="hallucination_blocked",
                        )
                        reply = "咱们这边不直接在聊天里发线路和账号信息的哈，都是发授权码和引导图，您在官网个人中心输入授权码就能自动激活～"

                    # === 铁闸 3：转真人暗号 / 关键词 → 飞书通知主人接手 ===
                    notify_human = "[[NOTIFY_HUMAN]]" in reply
                    reply = reply.replace("[[NOTIFY_HUMAN]]", "").strip()
                    if not notify_human and (
                        _re.search(HUMAN_REQUEST_BUYER_RE, message or "")
                        or _re.search(HUMAN_HANDOFF_REPLY_RE, reply)
                    ):
                        notify_human = True

                    # === 铁闸 4：发图一致性——回复里说了发图、或已领码/已下单买家问图，就必须真发 ===
                    if "[[SEND_GUIDE_IMG]]" not in reply:
                        force_img = self._reply_claims_guide_img(reply)
                        if not force_img and _re.search(BUYER_ASKS_GUIDE_RE, message or ""):
                            force_img = await self._buyer_has_trial_or_order(user_id, cookie_id, db_session)
                        if force_img:
                            logger.info(f"【{cookie_id}】发图一致性兜底：强制补发激活指引图 (chat_id={chat_id})")
                            reply = reply + "[[SEND_GUIDE_IMG]]"

                    # 剥离内部发图暗号后再存入对话历史，同时把暗号透传给 auto_reply_chat.py 通过活 WebSocket 真发激活图
                    need_guide_img = "[[SEND_GUIDE_IMG]]" in reply
                    clean_reply_for_db = reply.replace("[[SEND_GUIDE_IMG]]", "").strip()
                    if not clean_reply_for_db:
                        clean_reply_for_db = "好的，激活指引图发您了，按图在官网个人中心操作就行～" if need_guide_img else ""
                    if not clean_reply_for_db:
                        return None

                    # 保存AI回复（带重试机制，防止连接丢失）
                    await self._save_ai_message_with_retry(
                        cookie_id, chat_id, user_id, item_id, clean_reply_for_db, intent
                    )
                    logger.info(f"【{cookie_id}】AI回复生成成功: {clean_reply_for_db[:50]}... (guide_img={need_guide_img}, notify_human={notify_human})")
                    if need_guide_img:
                        reply = clean_reply_for_db + "\n[[SEND_GUIDE_IMG]]"
                    else:
                        reply = clean_reply_for_db
                    if notify_human:
                        notify_owner(
                            title="🙋 闲鱼买家请求真人接手",
                            reason="买家要求转真人/找店主，或 AI 回复表示需要店主确认，请到闲鱼接手该会话",
                            chat_id=chat_id, item_id=item_id, dedup_reason="notify_human",
                            ttl=1800,
                        )
                
                return reply
                
        except Exception as e:
            logger.error(f"【{cookie_id}】AI回复生成失败: {type(e).__name__}: {e}")
            notify_owner(
                title="⚠️ 闲鱼 AI 客服异常",
                reason=f"AI 回复生成失败：{type(e).__name__}，该条买家消息未自动回复",
                chat_id=chat_id, item_id=item_id, dedup_reason=f"ai_error:{type(e).__name__}",
            )
            return None
    
    def _on_sale_ids_when_paused(self) -> Optional[set]:
        """停发期间平台真实在售的商品 ID；None 表示未停发，沿用商品表。模块读取失败按无在售处理。"""
        import importlib
        import sys as _sys
        try:
            if SOCIAL_OPS_DIR not in _sys.path:
                _sys.path.append(SOCIAL_OPS_DIR)
            return importlib.import_module("xianyu_item_status").on_sale_ids_when_paused()
        except Exception as e:  # noqa: BLE001
            logger.error(f"读取闲鱼在售快照失败，按无在售处理: {type(e).__name__}: {e}")
            return set()

    async def _build_item_context(
        self, cookie_id: str, item_id: str, item_info: Dict[str, Any], db_session: AsyncSession
    ) -> tuple:
        """返回 (商品信息, 下架/无在售说明, 全店是否无在售)。"""
        # 商品表只增不删，下架商品仍在表里；停发期间以平台真实状态为准
        live_ids = self._on_sale_ids_when_paused()
        ownership = await self._resolve_item_ownership(cookie_id, item_id, item_info)
        if live_ids is not None and ownership == "on_sale" and str(item_id) not in live_ids:
            ownership = "off_sale_owned"
        off_sale = ownership == "off_sale_owned"
        if not off_sale and live_ids != set():
            item_desc = f"商品标题: {self._shorten_text(item_info.get('title', '未知'), 120)}\n"
            item_desc += f"商品价格: {item_info.get('price', '未知')}元\n"
            item_desc += f"商品描述: {self._extract_readable_item_desc(item_info.get('desc'))}"
            return item_desc, "", False

        summary = "" if live_ids == set() else await self._build_on_sale_summary(cookie_id, db_session, live_ids)
        if off_sale:
            old_title = await self._lookup_owned_item_title(cookie_id, item_id)
            item_desc = f"商品标题: {self._shorten_text(old_title or '本店旧商品', 120)}（该旧链接已下架停拍）\n"
        else:
            item_desc = "商品标题: 买家未指定商品\n"

        if summary:
            item_desc += "商品价格: 旧链接已下架，不要报这个旧链接的价格，以当前在售新链接各规格标价为准\n"
            item_desc += "商品描述: 本店旧商品链接，已下架"
            return item_desc, (
                f"\n【重要状态：买家当前咨询的这个旧商品链接（ID: {item_id}）已经下架停拍！】"
                "你必须如实告诉买家这个旧链接已经下架停拍、没法直接拍这个链接（严禁假装旧链接还能拍）；"
                "同时自然引导买家：店里正常营业，点我头像进闲鱼主页就能看到当前在售的对应周期新链接"
                f"（当前在售：{summary}），在售链接下单后都是自动发码；"
                "不要主动承诺顺延或记录保留，买家问到续期或老账号时严格按以下规则说："
                f"{RENEWAL_RULE_TEXT}并正常解答买家的具体问题。\n"
            ), False

        item_desc += "商品价格: 目前没有可拍的链接，不要报任何档位价格\n"
        item_desc += "商品描述: 本店目前在闲鱼暂无在售商品链接"
        old_link = f"买家咨询的这个旧链接（ID: {item_id}）已经下架停拍；" if off_sale else ""
        return item_desc, (
            f"\n【重要状态（优先级最高，与系统设定冲突时一律以本段为准）：{old_link}本店目前在闲鱼暂无在售商品链接！】\n"
            "- 系统设定里的价目表、「当前在售」、建议拍某个规格或体验档、发放免费试用等说法目前全部失效；"
            "严禁让买家去闲鱼主页找或拍新链接，严禁报价，严禁说过几天会重新上架，严禁输出 [[ISSUE_TRIAL:pro]]；"
            "也严禁在聊天中发送任何网址、域名、微信、TG 等站外联系方式。\n"
            "- 买家是已购买过的老用户，咨询播放器使用、激活或续期规则：正常解答，不必主动提下架；"
            "追问个人中心怎么进、怎么激活时，可在末尾输出 [[SEND_GUIDE_IMG]] 发激活指引图；"
            f"问到续期或老账号时严格按以下规则说：{RENEWAL_RULE_TEXT}\n"
            "- 买家想新购、试用、体验、买码续期，或续期遇到困难、需要店主人工处理："
            "如实说明店里目前在闲鱼暂无在售链接、已帮他通知店主跟进，并在末尾输出 [[NOTIFY_HUMAN]]。\n"
        ), True

    async def _resolve_item_ownership(self, cookie_id: str, item_id: str, item_info: Dict[str, Any]) -> str:
        """在售表查不到商品时，再判断是否本店已下架商品。出错返回 unknown（按原逻辑处理，不崩）。"""
        if not item_id or (item_info or {}).get("title") != "商品信息获取失败":
            return "on_sale" if item_id else "unknown"
        try:
            from app.services.xianyu.rate_service import classify_item_ownership
            return await classify_item_ownership(cookie_id, item_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"【{cookie_id}】AI 引擎二次判定商品归属失败，按普通流程处理: {type(e).__name__}: {e}")
            return "unknown"

    async def _lookup_owned_item_title(self, cookie_id: str, item_id: str) -> str:
        try:
            from app.services.xianyu.rate_service import OWNED_ITEMS_HISTORY_FILE
            from pathlib import Path
            p = Path(OWNED_ITEMS_HISTORY_FILE)
            if p.exists():
                rec = (json.loads(p.read_text(encoding="utf-8")).get(str(cookie_id)) or {}).get(str(item_id)) or {}
                return str(rec.get("title") or "")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"【{cookie_id}】读取历史商品标题失败: {type(e).__name__}: {e}")
        return ""

    async def _build_on_sale_summary(
        self, cookie_id: str, db_session: AsyncSession, live_ids: Optional[set] = None
    ) -> str:
        """从 xy_catalog_items 汇总在售档位价格（按 SKU 实价），失败返回空串。live_ids 非 None 时只算其中的商品。"""
        import re as _re
        try:
            from common.models.xy_catalog_item import XYCatalogItem
            account = await self._get_account(cookie_id, db_session)
            if not account:
                return ""
            rows = (await db_session.execute(
                select(XYCatalogItem.item_id, XYCatalogItem.title, XYCatalogItem.metadata_json)
                .where(XYCatalogItem.account_pk == account.id)
            )).all()
            tiers: Dict[int, Dict[str, float]] = {}
            for row_item_id, title, meta in rows:
                if live_ids is not None and str(row_item_id) not in live_ids:
                    continue
                title = title or ""
                m = _re.search(r"(\d+)\s*天", title)
                days = int(m.group(1)) if m else (30 if "月" in title else 90 if "季" in title else 365 if "年" in title else 0)
                if not days:
                    continue
                detail = (meta or {}).get("detail")
                if isinstance(detail, str):
                    try:
                        detail = json.loads(detail)
                    except Exception:
                        detail = {}
                skus = (detail or {}).get("idle_item_sku_list") or []
                bucket = tiers.setdefault(days, {})
                for sku in skus:
                    spec = "/".join(str(x.get("value") or "") for x in (sku.get("specs") or []))
                    try:
                        val = float(sku.get("price"))
                    except (TypeError, ValueError):
                        continue
                    if spec and (spec not in bucket or val < bucket[spec]):
                        bucket[spec] = val
            labels = {3: "3天体验", 30: "月享30天", 90: "季享90天", 365: "年享365天"}
            parts = []
            for days in (30, 90, 365, 3):
                bucket = tiers.get(days) or {}
                if not bucket:
                    continue
                prices = " / ".join(
                    f"{spec} {('%g' % val)}元" for spec, val in sorted(bucket.items(), key=lambda kv: kv[1])
                )
                parts.append(f"{labels[days]}：{prices}")
            return "；".join(parts)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"【{cookie_id}】汇总在售档位失败: {type(e).__name__}: {e}")
            return ""

    def _reply_claims_guide_img(self, reply: str) -> bool:
        """回复里同句或相邻句同时出现「指引图」类名词与「发您」类动作，视为承诺发图。"""
        import re as _re
        sents = [x for x in _re.split(r"[。！!？?\n～~]+", reply or "") if x.strip()]
        for i, sent in enumerate(sents):
            window = sent + (sents[i + 1] if i + 1 < len(sents) else "")
            if _re.search(GUIDE_IMG_NOUN_RE, sent) and _re.search(GUIDE_IMG_SEND_RE, window):
                return True
            if _re.search(GUIDE_IMG_SEND_RE, sent) and _re.search(GUIDE_IMG_NOUN_RE, window):
                return True
        return False

    async def _buyer_has_trial_or_order(self, user_id: str, cookie_id: str, db_session: AsyncSession) -> bool:
        uid = str(user_id or "").strip()
        if not uid:
            return False
        try:
            from pathlib import Path
            p = Path(ISSUED_TRIALS_FILE)
            if p.exists() and uid in ((json.loads(p.read_text(encoding="utf-8")).get("users")) or {}):
                return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"【{cookie_id}】读取试用记录失败: {type(e).__name__}: {e}")
        try:
            row = (await db_session.execute(
                select(XYOrder.id).where(XYOrder.buyer_id == uid, XYOrder.account_id == cookie_id).limit(1)
            )).first()
            return bool(row)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"【{cookie_id}】查询买家订单失败: {type(e).__name__}: {e}")
            return False

    async def _save_ai_message_with_retry(
        self,
        cookie_id: str,
        chat_id: str,
        user_id: str,
        item_id: str,
        content: str,
        intent: str,
        max_retry: int = 3
    ) -> bool:
        """保存AI聊天消息（带重试机制）
        
        Args:
            cookie_id: Cookie ID
            chat_id: 会话ID
            user_id: 用户ID
            item_id: 商品ID
            content: 消息内容
            intent: 意图
            max_retry: 最大重试次数
        Returns:
            是否保存成功
        """
        for attempt in range(max_retry):
            try:
                async with async_session_maker() as db_session:
                    ai_message = AIChatMessage(
                        chat_id=chat_id,
                        cookie_id=cookie_id,
                        user_id=user_id,
                        item_id=item_id,
                        role="assistant",
                        content=content,
                        intent=intent,
                        created_at=datetime.now(timezone.utc),
                    )
                    db_session.add(ai_message)
                    await db_session.commit()
                    return True
            except Exception as e:
                if attempt < max_retry - 1:
                    logger.warning(f"【{cookie_id}】保存AI消息失败，重试({attempt + 1}/{max_retry}): {type(e).__name__}")
                    await asyncio.sleep(0.5)
                else:
                    logger.error(f"【{cookie_id}】保存AI消息最终失败: {type(e).__name__}: {e}")
        return False


# 全局AI回复引擎实例
_ai_reply_engine: Optional[AIReplyEngine] = None


def get_ai_reply_engine() -> AIReplyEngine:
    """获取全局AI回复引擎"""
    global _ai_reply_engine
    if _ai_reply_engine is None:
        _ai_reply_engine = AIReplyEngine.get_instance()
    return _ai_reply_engine
