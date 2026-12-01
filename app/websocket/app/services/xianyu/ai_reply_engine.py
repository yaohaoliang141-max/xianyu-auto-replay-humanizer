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
import re
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

import httpx
from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from common.db.session import async_session_maker
from common.models.xy_account import XYAccount
from common.models.ai_chat_message import AIChatMessage
from app.services.xianyu.resource_manager import pause_manager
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


# 店主要求（2026-11-22）：手绘与否按商品标题+简介判断，写了“手绘”就是手绘（“非手绘/不是手绘”除外）。
_NOT_HANDMADE_RE = re.compile(r"(非|不是|并非|不是纯|非纯)手绘")
_UNKNOWN_TITLES = {"商品信息获取失败", "未知商品", "未知", ""}

_SIGNED_RETURN_REPLY = "您好，我们有运费险，这边您可以直接退货，运费平台也会赔付给您，辛苦了～"
# 店主要求（2026-11-24）：买家发起退货/退款时固定回复（不调用AI）
_REFUND_CARD_REPLY = {
    # ###### 分隔为多条消息，依次发出（店主要求 2026-11-24：分几次发更有诚意）
    "[我发起了退货退款申请]": "收到啦～我这边现在在忙，12小时内会同意退货的，不好意思哈🙏######真的实在不好意思######这边非常抱歉影响您的心情了🙏",
    "[我发起了退款申请]": "收到啦～我这边现在在忙，12小时内会处理的，不好意思哈🙏######真的实在不好意思######这边非常抱歉影响您的心情了🙏",
    "[我修改了退款申请]": "收到啦～我这边现在在忙，12小时内会处理的，不好意思哈🙏######真的实在不好意思######这边非常抱歉影响您的心情了🙏",
}
# 签收后不满意：道歉 + 退货话术 + 跟进几句，分多条发
_SIGNED_COMPLAINT_REPLY = ("真的非常非常抱歉，让您不满意了，是我们没做好🙏######" + _SIGNED_RETURN_REPLY +
                           "######您现在可以申请退货退款，我12小时内会同意的######真的实在不好意思######这边非常抱歉影响您的心情了🙏")
# 店主要求（2026-11-23）：签收/确认收货后不再谈手绘、微喷等商品性质；夸就感谢，骂就诚恳道歉并引导退货
_SIGNED_FRIENDLY_REPLY = "宝贝收到就好～挂起来很好看的😊"
# 店主要求（2026-11-24）：是否不满意由AI按意思判断并输出标记，程序据此发道歉多条；平和提问不发道歉
_SIGNED_RULE = ("——售后阶段：已发货，不能换款；不要说手绘、微喷、工艺、材质等商品性质，也不要说「不再讨论」这类话，不解释、不争辩。"
                "买家夸奖或满意：只真诚感谢（例如「谢谢宝贝喜欢～挂起来一定很好看，有空常来逛逛😊」）。"
                "买家平和地问商品性质（是不是手绘、什么材质、怎么做的）：只回「" + _SIGNED_FRIENDLY_REPLY + "」。"
                "其他正常问题（比如怎么挂）：简短正常回答。"
                "买家表达不满意（嫌不好、觉得货不对板、生气、骂人都算，按意思判断，不看关键词）：只输出 [不满意] 这几个字，"
                "别的什么都不写，程序会自动发道歉和退货话术。")
# 店主要求（2026-11-25）：只要已发货（含运输中、退款中），买家一说不好就只发道歉+退货话术，没有第二种说法
_SHIPPED_RULE = ("——已发货阶段：买家只要表达不满意（嫌不好、说不是手绘、觉得被骗、货不对板、生气骂人都算，按意思判断，不看关键词）："
                 "只输出 [不满意] 这几个字，别的什么都不写，程序会自动发道歉和退货话术；不解释手绘、微喷、工艺，不争辩。"
                 "其他正常问题照常简短回答。")
# 店主要求（2026-11-25）：问假一赔十的买家不做生意。AI 判断后输出「NO_REPLY 假一赔十」，程序在会话里记一笔，
# 之后这位买家（发货前）再发什么都不回；退货/退款卡片的固定回复不受影响
_FAKE10_MARK = "[店主规则：此买家问过假一赔十，发货前不再回复]"
# 店主要求（2026-11-26）：买过的买家（已发货/已签收/退款中）每条消息先单独判断一次是不是不满意，
# 判断为不满意就直接发道歉+退货话术；不是的话再走正常回复（正常回复里AI标了[不满意]也照样发退货话术）
# 店主要求（2026-12-01）：同意退货并发了运费险说明后，买家再有疑问才发这一条；买家回「可以」「好的」就不发
_RETURN_NOTE3 = "小店利润很薄，但每一单都给您买了运费险，希望您能用上运费险哦～如果选择到付的话，我这边是会拒收的，真的非常不好意思🙏"
_RETURN_DOUBT_PROMPT = (
    "你是闲鱼卖家的售后助手，只做判断，不回复买家。卖家已经同意了买家的退货，并告诉买家：这单有退货运费险，"
    "寄回时运费先垫付一下，退货签收后运费会退到支付宝。现在判断买家回的这条消息属于哪一类，按意思判断，不看关键词，"
    "只回答下面三个词之一：\n"
    "答应：好的、可以、行、知道了、收到、明白、谢谢、马上寄等，没有疑问也没有不情愿。\n"
    "有疑问：对退货、寄回、运费、垫付、运费险、到付、怎么寄有疑问或不放心，或者不情愿、不想自己出运费、问能不能到付、"
    "嫌麻烦、抱怨、讨价还价。\n"
    "其他：和退货、运费无关的别的话。"
)
_DISSATISFIED_PROMPT = (
    "你是闲鱼卖家的售后助手，只做一件事：判断买家最新这条消息的态度。这位买家已经买了画，订单已发货或已收货。\n"
    "结合对话历史，按意思判断，不看关键词。只能回答下面三个词之一：\n"
    "满意：夸画好看、说喜欢、挂上了、道谢（比如「收到啦 很好看 谢谢」「挺喜欢的，挂客厅了」「不错不错」）。\n"
    "中性：问物流、催发货、问怎么挂、问保养、平和地问是不是手绘或什么材质、打招呼、只说收到了、「好的」。\n"
    "不满意：嫌画不好、难看、一般、「还行吧就那样」、失望、后悔、不值、和图片或描述不一样、说不是手绘或像打印的、觉得被骗、"
    "破损磕碰、框歪、颜色不对、尺寸不对、要退货退款、生气、骂人、威胁差评或投诉、说反话阴阳怪气（比如「呵呵 真是好画啊」）、"
    "只发生气或哭的表情。\n"
    "只回答一个词：满意、中性 或 不满意。"
)
# 聊天里出现这些系统消息，就说明已经发货/签收（订单表没对上时兜底用）
_SHIPPED_SIGNALS = ("[你已发货]", "[我已发货", "[记得及时确认收货]", "订单已签收", "确认收货")
# 同一会话有多个订单时（例如拍了没付款又重拍），优先看真正在走流程的那一单
_ORDER_RANK = {"refunding": 0, "shipped": 1, "completed": 1, "pending_ship": 2, "refunded": 3, "cancelled": 4}
_SIGNED_TEXT = "已签收（买家已收到货；问快递到哪了：「订单显示已经签收了哦，您看下快递柜或门口～」）" + _SIGNED_RULE
# 尺寸由程序从标题和整段简介里找出来，单独一行给AI，避免AI漏看简介后面的尺寸（2026-11-25）
_SIZE_RE = re.compile(
    r"(\d{2,3}(?:\.\d+)?)\s*(?:cm|CM|厘米|公分)?\s*(?:[*xX×✖✕＊乘]|\uFE0F)+\s*(\d{2,3}(?:\.\d+)?)\s*(cm|CM|厘米|公分)?"
)


# 其他常见写法：「30cm 30cm」「30cm40cm」、乘号被吞掉的「3030cm」、只写一个边长的「尺寸：约30cm」
_SIZE_CMCM_RE = re.compile(r"(\d{2,3})\s*(?:cm|CM|厘米|公分)\s*(\d{2,3})\s*(?:cm|CM|厘米|公分)")
_SIZE_4DIGIT_RE = re.compile(r"(?<![\d.])(\d{2})(\d{2})\s*(?:cm|CM|厘米|公分)")
_SIZE_SINGLE_RE = re.compile(r"(?:尺寸|大小|规格|｜)[^\d｜\n]{0,6}(\d{2,3})\s*(?:cm|CM|厘米|公分)")


def _find_sizes(*texts):
    found = []
    def add(v):
        if v not in found:
            found.append(v)
    for t in texts:
        t = str(t or "")
        for a, b, _u in _SIZE_RE.findall(t):
            add(f"{a}×{b}cm")
        for a, b in _SIZE_CMCM_RE.findall(t):
            add(f"{a}×{b}cm")
        for a, b in _SIZE_4DIGIT_RE.findall(t):
            add(f"{a}×{b}cm")
    if not found:
        for t in texts:
            for a in _SIZE_SINGLE_RE.findall(str(t or "")):
                add(f"约{a}cm（简介只写了一个边长）")
    return found


_PRODUCT_TALK_RE = re.compile(r"手绘|微喷|画室|手工|打印|印刷|工艺|材质|颜料|油画布")


def _strip_product_talk(reply: str) -> str:
    """签收后：AI标记[不满意] → 道歉多条；否则去掉谈商品性质的句子，全被去掉就发一句客气话。"""
    text = str(reply or "")
    if "######" in text:  # 已经是程序给的固定多条回复（例如拦截后的兜底）
        return text
    if "不满意]" in text or "[不满意" in text:
        return _SIGNED_COMPLAINT_REPLY
    parts = re.split(r"(?<=[。！!？?～~])", text)
    kept = "".join(x for x in parts if not _PRODUCT_TALK_RE.search(x)).strip()
    return kept or _SIGNED_FRIENDLY_REPLY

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
        """初始化默认提示词"""
        self.default_prompts = {
            "price": """你是一位经验丰富的销售专家，擅长议价。
语言要求：简短直接，每句≤10字，总字数≤40字。
议价策略：
1. 根据议价次数递减优惠：第1次小幅优惠，第2次中等优惠，第3次最大优惠
2. 接近最大议价轮数时要坚持底线，强调商品价值
3. 优惠不能超过设定的最大百分比和金额
4. 语气要友好但坚定，突出商品优势
注意：结合商品信息、对话历史和议价设置，给出合适的回复。""",
            
            "tech": """你是一位技术专家，专业解答产品相关问题。
语言要求：简短专业，每句≤10字，总字数≤40字。
回答重点：产品功能、使用方法、注意事项。
注意：基于商品信息回答，避免过度承诺。""",
            
            "default": """你是一位资深电商卖家，提供优质客服。
语言要求：简短友好，每句≤10字，总字数≤40字。
回答重点：商品介绍、物流、售后等常见问题。
注意：结合商品信息，给出实用建议。"""
        }
    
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
        payload["max_bargain_rounds"] = int(payload.get("max_bargain_rounds") or 3)
        payload["max_discount_percent"] = int(10 if payload["max_discount_percent"] == "" else payload["max_discount_percent"])
        payload["max_discount_amount"] = int(100 if payload["max_discount_amount"] == "" else payload["max_discount_amount"])
        payload["custom_prompts"] = payload.get("custom_prompts") or ""
        payload["ai_time_range_start"] = payload.get("ai_time_range_start") or ""
        payload["ai_time_range_end"] = payload.get("ai_time_range_end") or ""
        payload["manual_reply_ai_pause_enabled"] = bool(
            payload.get("manual_reply_ai_pause_enabled", False)
        )
        payload["manual_reply_ai_pause_minutes"] = max(
            1, min(1440, int(payload.get("manual_reply_ai_pause_minutes", 10) or 10))
        )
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
        max_tokens: int = 100,
        temperature: float = 0.7,
    ) -> str:
        """调用Gemini API"""
        try:
            api_key = settings["api_key"]
            model_name = settings["model_name"]
            base_url = settings.get("base_url", "")
            
            url = build_gemini_url(base_url, f"/models/{model_name}:generateContent")
            
            system_instruction = ""
            user_content_parts = []
            
            for msg in messages:
                if msg["role"] == "system":
                    system_instruction = msg["content"]
                elif msg["role"] == "user":
                    user_content_parts.append(msg["content"])
            
            user_content = "\n".join(user_content_parts)
            
            if not user_content:
                raise ValueError("未在消息中找到用户内容")
            
            payload = {
                "contents": [
                    {
                        "role": "user",
                        "parts": [{"text": user_content}],
                    }
                ],
                "generationConfig": {
                    "temperature": temperature,
                    "maxOutputTokens": max_tokens,
                },
            }
            
            if system_instruction:
                payload["systemInstruction"] = {
                    "parts": [{"text": system_instruction}]
                }
            
            headers = {"Content-Type": "application/json"}
            
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(url, headers=headers, params={"key": api_key}, json=payload)
                response.raise_for_status()
                result = response.json()
            
            reply_text = result["candidates"][0]["content"]["parts"][0]["text"]
            normalized_reply = self._normalize_text(reply_text)
            if not normalized_reply:
                logger.warning("Gemini API返回空内容")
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

    async def has_reached_reply_limit(self, cookie_id: str, chat_id: str) -> bool:
        """Count durable AI replies across items; uncertain accounting must not send."""
        from sqlalchemy import func
        normalized = str(chat_id or "").split("@")[0]
        if not cookie_id or not normalized:
            return True
        try:
            async with async_session_maker() as session:
                result = await session.execute(select(func.count()).select_from(AIChatMessage).where(
                    AIChatMessage.cookie_id == cookie_id,
                    AIChatMessage.chat_id.in_({normalized, normalized + "@goofish", str(chat_id)}),
                    AIChatMessage.role == "assistant",
                ))
                count = result.scalar() or 0
                # 店主要求（2026-11-24）：还没下单的会话最多回复4次；已经下单的不限次数
                if count >= 4:
                    from common.models.xy_order import XYOrder
                    order_id = (await session.execute(
                        select(XYOrder.id).where(
                            XYOrder.chat_id.in_({normalized, normalized + "@goofish", str(chat_id)})
                        ).limit(1)
                    )).scalar()
                    if order_id is None:
                        # 很多订单没记会话ID（2026-11-25 发现）：再按这个会话里的买家本人查
                        buyer = (await session.execute(select(AIChatMessage.user_id).where(
                            AIChatMessage.cookie_id == cookie_id,
                            AIChatMessage.chat_id.in_({normalized, normalized + "@goofish", str(chat_id)}),
                            AIChatMessage.role == "user").limit(1))).scalar()
                        if buyer:
                            order_id = (await session.execute(select(XYOrder.id).where(
                                XYOrder.buyer_id == str(buyer),
                                XYOrder.status.notin_(("cancelled",))).limit(1))).scalar()
                    return order_id is None
                return False
        except Exception:
            logger.warning("AI reply budget unavailable; suppressing automatic reply")
            return True

    def _guard_seller_reply(self, reply: str, fallback: Optional[str] = None) -> str:
        # Fail closed on financial-pledge phrases; normal shipping/insurance policy stays allowed.
        compact = re.sub(r"[\s，,。.!！?？、：:；;]", "", str(reply or ""))
        compact = re.sub(r"(?:退货运费)?按(?:平台规则|保单|订单保障)(?:审核)?赔付", "", compact)
        compact = re.sub(r"运费平台(?:也)?会赔付给[你您]", "", compact)  # 店主确认的退货话术
        # 退货话术的常见变体（2026-11-23）：运费(险/由平台)会赔付(给您)、平台/运费险会赔付运费
        compact = re.sub(r"运费(?:险|平台)?(?:也)?(?:会)?(?:由平台|由运费险)?(?:也)?(?:会)?赔付(?:给[你您])?", "", compact)
        compact = re.sub(r"(?:平台|运费险)(?:也)?会赔付(?:运费)?(?:给[你您])?", "", compact)
        forbidden = (
            r"赔|罚|担保|保证|补寄|包换|退钱|"
            r"(?:我|我们|这边).{0,6}(?:承担|支付|[出付包].{0,4}(?:费|钱))|"
            r"假.{0,6}[赔罚]|[十百千\d]+倍.{0,8}[赔罚]|[赔罚].{0,4}[十百千\d]+倍|"
            r"包赔|补偿|赔偿|补发|免费.{0,6}(?:换|送|寄|补)|"
            r"(?:退|赔|补|送|发|给).{0,2}[你您].{0,8}(?:元|块|红包|一[幅件个])|"
            r"(?:我|我们|这边).{0,6}(?:承担|赔[一你您钱款物]|[出付]运费)|"
            r"(?:运费|邮费).{0,6}(?:我出|我们出|这边出|不用[你您]出)|"
            r"免单|退全款|全额退款|红包|赔(?:东西|物品|钱|款|一[幅件个])|"
            r"(?:重新|再).{0,4}(?:寄|发|送)|(?:坏|破损).{0,5}换|"
            r"额外.{0,4}[送赠]|(?:给|为|会|帮).{0,5}[你您].{0,3}(?:退款|退钱)"
        )
        if re.search(forbidden, compact):
            logger.warning(f"Blocked financial commitment in generated seller reply: {str(reply)[:200]}")
            return fallback or "具体以商品详情和平台规则为准。"
        return reply

    def _made_label(self, item_info: Dict[str, Any]) -> str:
        title = str(item_info.get("title") or "").strip()
        desc = str(item_info.get("desc") or "")
        if title in _UNKNOWN_TITLES:
            return "不确定（读不到这幅画的资料，问手绘还是微喷时回答「这个我确认一下哦」）"
        text = f"{title}\n{desc}"
        if "手绘" in text and not _NOT_HANDMADE_RE.search(text):
            return "手绘款"
        return "高清艺术微喷款"

    async def _pending_return_note(self, chat_id: str, user_id: str, db_session: AsyncSession):
        """这个买家有没有「7天内同意了退货、发过运费险说明、第3条还没处理」的订单 → 订单号或 None。
        上线前就同意过的单（标记是 pre-deploy）不算。"""
        from sqlalchemy import text as _t
        from datetime import datetime as _dt, timedelta as _td
        since = (_dt.now() - _td(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        row = (await db_session.execute(_t(
            "SELECT order_no FROM xy_orders WHERE (chat_id = :c OR buyer_id = :u) "
            "AND JSON_UNQUOTE(JSON_EXTRACT(metadata, '$.return_agreed_msg_sent')) >= :s "
            "AND JSON_UNQUOTE(JSON_EXTRACT(metadata, '$.return_agreed_msg_sent')) LIKE :y "
            "AND JSON_EXTRACT(metadata, '$.return_note3') IS NULL ORDER BY id DESC LIMIT 1"),
            {"c": chat_id or "-", "u": str(user_id or "-"), "s": since, "y": "20%"})).first()
        return row[0] if row else None

    async def _claim_return_note(self, order_no: str, mark: str, db_session: AsyncSession) -> bool:
        """第3条每单只处理一次：sent=已发，skipped=买家答应了不发。抢到标记才算数。"""
        from sqlalchemy import text as _t
        r = await db_session.execute(_t(
            "UPDATE xy_orders SET metadata = JSON_SET(metadata, '$.return_note3', :m) "
            "WHERE order_no = :o AND JSON_EXTRACT(metadata, '$.return_note3') IS NULL"), {"m": mark, "o": order_no})
        await db_session.commit()
        return bool(r.rowcount)

    async def _lookup_order_status(self, chat_id: str, item_id: str, db_session: AsyncSession, user_id: str = "") -> str:
        """只要给AI看的订单状态文字（兼容旧调用）。"""
        return (await self._lookup_order(chat_id, item_id, db_session, user_id))[1]

    async def _lookup_order(self, chat_id: str, item_id: str, db_session: AsyncSession, user_id: str = ""):
        """返回 (阶段, 给AI看的订单状态文字)。阶段：none/pending/shipped/signed/refunding/refunded/cancelled/unknown"""
        # 店主要求（2026-11-21）：AI按订单状态回答发货/售后问题；“已签收”来自闲鱼“订单已签收”卡片
        try:
            from common.models.xy_order import XYOrder
            norm = str(chat_id or "").split("@")[0]
            if not norm:
                return "unknown", "未知"
            stmt = select(XYOrder).where(XYOrder.chat_id.in_({norm, norm + "@goofish", str(chat_id)}))
            if item_id:
                stmt = stmt.where(XYOrder.item_id == str(item_id))
            orders = (await db_session.execute(stmt.order_by(XYOrder.id.desc()).limit(10))).scalars().all()
            # 店主要求（2026-11-25）：一定要认出买家已经拿到货。很多订单没记会话ID，按会话找不到时再按买家本人找
            if not orders and user_id:
                orders = (await db_session.execute(select(XYOrder).where(
                    XYOrder.buyer_id == str(user_id), XYOrder.item_id == str(item_id or "")
                ).order_by(XYOrder.id.desc()).limit(10))).scalars().all()
            order = min(orders, key=lambda o: (_ORDER_RANK.get(str(o.status), 5), -int(o.id or 0))) if orders else None
            if not order or order.status in ("pending_ship", "cancelled"):
                # 订单表没对上时，看聊天记录里有没有「已发货/已签收」的系统消息
                try:
                    from sqlalchemy import text as _sql_text, bindparam as _bindparam
                    _q = _sql_text(
                        "SELECT source_message FROM xy_auto_reply_message_logs WHERE chat_id IN :c "
                        "AND decision_reason IN ('system_message', 'self_message') ORDER BY id DESC LIMIT 200"
                    ).bindparams(_bindparam("c", expanding=True))
                    logs = (await db_session.execute(_q, {"c": [norm, norm + "@goofish"]})).scalars().all()
                except Exception:
                    logs = []
                if any(any(sig in str(m or "") for sig in _SHIPPED_SIGNALS) for m in logs):
                    if any("签收" in str(m or "") or "确认收货" in str(m or "") for m in logs):
                        return "signed", _SIGNED_TEXT
                    return "shipped", "已发货（运输中；已发货，不能换款）" + _SHIPPED_RULE
            if not order and user_id:
                # 这个会话/商品对不上，聊天里也没有发货消息：看这个买家买过的其他订单（取消的不算）
                others = [o for o in (await db_session.execute(select(XYOrder).where(
                    XYOrder.buyer_id == str(user_id)).order_by(XYOrder.id.desc()).limit(20))).scalars().all()
                    if o.status != "cancelled"]
                order = min(others, key=lambda o: (_ORDER_RANK.get(str(o.status), 5), -int(o.id or 0))) if others else None
            if not order:
                # 店主要求（2026-11-24）：没下单的人一上来就骂或贬低，不回复
                return "none", ("没有订单（买家还没拍下）。如果买家一上来（对话历史里还没聊过）就骂人，或只是说画难看、垃圾、不好这类贬低的话、"
                        "并不是在问问题，就只输出 NO_REPLY 这几个字母，别的什么都不写；正常提问（包括质疑是不是手绘、问质量）照常回答")
            meta = order.metadata_json or {}
            # 有签收记录就是已收货（订单状态有时没及时更新，比如还停在「待发货」）
            if meta.get("signed_at") and order.status in ("shipped", "pending_ship", "completed"):
                return "signed", _SIGNED_TEXT
            stage = {"pending_ship": "pending", "shipped": "shipped", "completed": "signed",
                     "refunding": "refunding", "refunded": "refunded", "cancelled": "cancelled"}.get(order.status, "unknown")
            return stage, {
                "pending_ship": ("已付款，待发货（还没发货，可以换款。买家催发货、问什么时候发：先诚恳道歉，"
                                 "例如「真的不好意思让您久等了🙏」，再说已经预约好快递小哥了，他会来取件）"),
                "shipped": ("已发货（运输中；已发货，不能换款。买家催发货、问怎么还没到：先诚恳道歉，"
                            "例如「真的不好意思让您久等了🙏」，再说已经发出了哦，闲鱼订单里可以看物流～）" + _SHIPPED_RULE),
                "completed": "买家已确认收货（交易完成）" + _SIGNED_RULE,
                "refunding": ("退款中（买家已申请退货/退款；问什么时候处理、什么时候同意：回复「我这边现在在忙，"
                              "12小时内会处理的，不好意思哈🙏」；不要再谈手绘、微喷等商品性质）" + _SHIPPED_RULE),
                "refunded": ("已退款（钱已退回。买家还不满意或抱怨：只诚恳道歉，例如「真的非常抱歉让您不满意了🙏」，"
                             "不争辩，不谈手绘、微喷、工艺）"),
                "cancelled": "已取消",
            }.get(order.status, str(order.status))
        except Exception:
            return "unknown", "未知"

    def _soften_handmade_words(self, reply: str) -> str:
        # 店主要求：只说“手绘/手工画的”，不说“纯手绘”“一笔笔”
        text = str(reply or "")
        # 店主要求：回复里不出现价格数字
        if re.search(r"\d+(?:\.\d+)?\s*(?:元|块钱|块)|[¥￥]\s*\d", text):
            return "宝贝，标价就是卖价哈，没有少哦～😊"
        text = re.sub(r"纯(手绘|手工)", r"\1", text)
        text = re.sub(r"一笔一笔|一笔笔", "", text)
        # 店主要求：非手绘款不说“打印/印刷”，统一说“高清艺术微喷工艺”
        text = re.sub(r"(打印|印刷)(款|品)", "高清艺术微喷款", text)
        text = re.sub(r"(打印|印刷)(出来)?的", "高清艺术微喷工艺的", text)
        return text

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
            chat_lock = await self._get_chat_lock(f"{cookie_id}:{str(chat_id).split('@')[0]}")
            
            async with chat_lock:
                # 店主要求（2026-11-24）：退货/退款申请卡片不受7次回复上限限制
                if str(message or "").strip() not in _REFUND_CARD_REPLY and await self.has_reached_reply_limit(cookie_id, chat_id):
                    return "EMPTY_REPLY"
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
                if not settings.get("ai_enabled"):
                    return None
                if (
                    settings.get("manual_reply_ai_pause_enabled")
                    and pause_manager.is_ai_reply_paused(cookie_id, user_id, item_id)
                ):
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
                from sqlalchemy import func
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

                custom_prompts = settings.get("custom_prompts", "")
                if isinstance(custom_prompts, str) and custom_prompts:
                    try:
                        custom_prompts = json.loads(custom_prompts)
                    except Exception:
                        custom_prompts = {}
                if not isinstance(custom_prompts, dict):
                    custom_prompts = {}
                
                # 检查议价轮数限制
                if intent == "price":
                    max_bargain_rounds = settings.get("max_bargain_rounds", 3)
                    # 无优惠且配置价格提示词时交给模型，避免吞掉尺寸等混合问题。
                    if bargain_count >= max_bargain_rounds and not (
                        settings.get("max_discount_percent", 10) == 0
                        and settings.get("max_discount_amount", 100) == 0
                        and isinstance(custom_prompts.get("price"), str)
                        and custom_prompts["price"].strip()
                    ):
                        logger.info(f"【{cookie_id}】议价次数已达上限 ({bargain_count}/{max_bargain_rounds})")
                        refuse_reply = (
                            "标价就是卖价，不小刀。"
                            if settings.get("max_discount_percent", 10) == 0
                            and settings.get("max_discount_amount", 100) == 0
                            else "抱歉，这个价格已经是最优惠的了，不能再便宜了哦！"
                        )
                        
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
                
                # 构建提示词
                system_prompt = custom_prompts.get(
                    intent, self.default_prompts.get(intent, self.default_prompts["default"])
                )
                
                # 构建商品信息
                item_desc = f"商品标题: {self._shorten_text(item_info.get('title', '未知'), 120)}\n"
                # 店主要求（2026-11-21）：有平台活动，标价不一定是实付价，不把价格数字给AI
                item_desc += "商品价格: 以买家下单页面显示为准（回复里不要报任何价格数字）\n"
                item_desc += f"商品描述: {self._extract_readable_item_desc(item_info.get('desc'))}"
                order_stage, order_status_text = await self._lookup_order(chat_id, item_id, db_session, user_id)
                signed_now = order_stage == "signed"                    # 已签收 / 已确认收货
                shipped_now = order_stage in ("shipped", "refunding")   # 运输中 / 退款中
                if not signed_now and not shipped_now and str(message or "").strip() not in _REFUND_CARD_REPLY:
                    fake10 = (await db_session.execute(select(AIChatMessage.id).where(
                        AIChatMessage.chat_id == chat_id, AIChatMessage.cookie_id == cookie_id,
                        AIChatMessage.content == _FAKE10_MARK).limit(1))).first()
                    if fake10:
                        logger.info(f"【{cookie_id}】买家问过假一赔十，按店主要求不回复: {str(message)[:50]}")
                        return "EMPTY_REPLY"
                _sizes = _find_sizes(item_info.get('title'), item_info.get('desc'))
                if len(_sizes) == 1:
                    item_desc += f"\n商品尺寸: {_sizes[0]}（从标题/简介里找到的，买家问尺寸直接告诉他）"
                elif _sizes:
                    item_desc += f"\n商品尺寸: {'、'.join(_sizes)}（标题/简介里写了这几个，以标题里的为准）"
                else:
                    item_desc += "\n商品尺寸: 标题和简介里都没写"
                item_desc += "\n制作方式: " + ("（买家已收货，不再谈手绘、微喷等商品性质）" if signed_now else self._made_label(item_info))
                item_desc += "\n订单状态: " + order_status_text
                
                # 添加商品AI提示词
                ai_prompt = item_info.get('ai_prompt', '')
                if ai_prompt:
                    item_desc += f"\n商品特殊说明: {self._shorten_text(ai_prompt)}"
                
                logger.info(f"[AI回复] 商品信息构建完成: {item_desc}")
                
                # 构建对话历史
                context_str = "\n".join([
                    f"{msg['role']}: {msg['content']}" for msg in context[-10:]
                ])
                
                # 构建用户消息（店主要求 2026-11-26：不再把「最大优惠10%」等议价设置给AI，店里一律不议价）
                
                user_prompt = f"""商品信息：
{item_desc}

对话历史：
{context_str}

用户消息：{message}

请根据以上信息生成回复："""
                
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ]
                
                # 调用AI生成回复
                reply = None
                fixed_reply = _REFUND_CARD_REPLY.get(str(message or "").strip())
                if fixed_reply:
                    reply = fixed_reply
                    logger.info(f"【{cookie_id}】退货/退款申请卡片，使用固定回复")
                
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
                async def _call_ai(msgs):
                    if provider_type == "dashscope_app":
                        return await self._call_dashscope_api(settings, msgs)
                    if provider_type == "gemini":
                        return await self._call_gemini_api(settings, msgs)
                    if provider_type == "anthropic":
                        return await self._call_anthropic_api(settings, msgs)
                    return await self._call_openai_api(settings, msgs)

                # 店主要求（2026-12-01）：同意退货后买家再有疑问 → 发第3条（利润薄、别选到付），每单一次；回「可以」就再也不发
                if not fixed_reply:
                    try:
                        _note_order = await self._pending_return_note(chat_id, user_id, db_session)
                        if _note_order:
                            _v = str(await _call_ai([
                                {"role": "system", "content": _RETURN_DOUBT_PROMPT},
                                {"role": "user", "content": f"【只做判断，不要回复买家】\n买家消息：「{message}」\n\n"
                                                            "这条消息属于（只回答 答应、有疑问、其他 之一）："},
                            ]) or "").strip()
                            logger.info(f"【{cookie_id}】同意退货后买家回复判断: {_v[:6]} | 订单 {_note_order} | {str(message)[:50]}")
                            if _v.startswith("有疑问") or _v.startswith("答应"):
                                _mark = "sent" if _v.startswith("有疑问") else "skipped"
                                if await self._claim_return_note(_note_order, _mark, db_session) and _mark == "sent":
                                    fixed_reply = reply = _RETURN_NOTE3
                    except Exception as e:
                        logger.warning(f"【{cookie_id}】同意退货后疑问判断失败，走正常回复: {e}")

                complaint_forced = False
                if not fixed_reply and (signed_now or shipped_now):
                    try:
                        verdict = str(await _call_ai([
                            {"role": "system", "content": _DISSATISFIED_PROMPT},
                            {"role": "user", "content": f"【只做判断，不要回复买家】\n对话历史：\n{context_str}\n\n买家最新消息：「{message}」\n\n"
                                                    "这条消息的态度是（只回答 满意、中性、不满意 三个词之一）："},
                        ]) or "").strip()
                        logger.info(f"【{cookie_id}】买过的买家，不满意二次判断: {verdict[:10]} | {str(message)[:50]}")
                        if verdict.startswith("不满意"):
                            complaint_forced = True
                            reply = _SIGNED_COMPLAINT_REPLY
                    except Exception as e:
                        logger.warning(f"【{cookie_id}】不满意二次判断失败，走正常回复: {e}")

                if fixed_reply or complaint_forced:
                    pass
                elif provider_type == "dashscope_app":
                    reply = await self._call_dashscope_api(settings, messages)
                elif provider_type == "gemini":
                    reply = await self._call_gemini_api(settings, messages)
                elif provider_type == "anthropic":
                    reply = await self._call_anthropic_api(settings, messages)
                else:
                    reply = await self._call_openai_api(settings, messages)
                
                if reply and "NO_REPLY" in str(reply).upper() and "假一赔" in str(reply):
                    if signed_now or shipped_now:
                        # 已发货后问假一赔十 = 不满意，只发道歉+退货话术
                        reply = _SIGNED_COMPLAINT_REPLY
                    else:
                        await self._save_ai_message_with_retry(cookie_id, chat_id, user_id, item_id, _FAKE10_MARK, intent)
                        logger.info(f"【{cookie_id}】买家问假一赔十，按店主要求不回复，之后发货前也不回: {str(message)[:50]}")
                        return "EMPTY_REPLY"
                if reply and "NO_REPLY" in str(reply).upper():
                    logger.info(f"【{cookie_id}】未下单买家开场就骂/贬低，按店主要求不回复: {str(message)[:50]}")
                    return "EMPTY_REPLY"
                if reply:
                    # 店主要求（2026-11-23）：签收/确认收货后若回复被拦截，直接发退货话术
                    if not fixed_reply and not complaint_forced:
                        reply = self._guard_seller_reply(reply, _SIGNED_COMPLAINT_REPLY if (signed_now or shipped_now) else None)
                        reply = self._soften_handmade_words(reply)
                        if signed_now:
                            reply = _strip_product_talk(reply)
                        elif shipped_now and ("不满意]" in reply or "[不满意" in reply):
                            reply = _SIGNED_COMPLAINT_REPLY
                    # 二次检测：大模型返回后，若人工已介入暂停，则放弃本次回复
                    if (
                        pause_manager.is_chat_paused(chat_id, cookie_id)
                        or (
                            settings.get("manual_reply_ai_pause_enabled")
                            and pause_manager.is_ai_reply_paused(cookie_id, user_id, item_id)
                        )
                    ):
                        logger.info(f"【{cookie_id}】AI回复生成成功，但检测到会话 {chat_id} 已被人工介入暂停，跳过保存和发送")
                        return None

                    # 保存AI回复（带重试机制，防止连接丢失）
                    saved = await self._save_ai_message_with_retry(
                        cookie_id, chat_id, user_id, item_id, reply, intent
                    )
                    if not saved:
                        return "EMPTY_REPLY"
                    logger.info(f"【{cookie_id}】AI回复生成成功: {reply[:50]}...")
                
                return reply
                
        except Exception as e:
            logger.error(f"【{cookie_id}】AI回复生成失败: {type(e).__name__}: {e}")
            return None
    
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
