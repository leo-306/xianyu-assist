"""红黄绿三级违禁词合规检测器（PIPE-1）。

- RED：涉币/外挂/私服服务端/灰黑产支付/盗版影视采集/擦边引流等，``strict`` 模式直接拦截。
- YELLOW：网赚/暴利/破解等夸大敏感词，告警并可被替换词典或 AI 脱敏改写。
- GREEN：放行。

词库可通过 ``global_config.yml`` 的 ``COMPLIANCE`` 段或 ``system_settings.compliance_wordlist``（JSON）增删：
``{"red": [...], "yellow": [...], "replacements": {"词": "安全词"}}``
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

COMPLIANCE_MODES = ("strict", "warn", "off")

DEFAULT_RED = [
    # 涉币 / 区块链 / 资金盘
    "虚拟货币", "虚拟币", "比特币", "以太坊", "USDT", "泰达币", "区块链", "ICO", "矿机", "挖矿", "炒币",
    "公链", "盗U", "撸U", "微盘", "哈希竞猜", "OTC", "承兑", "币币交易",
    # 外挂 / 游戏私服架设端（实名闲鱼号重灾区）
    "外挂", "修改器", "辅助器", "私服", "GM后台", "GM授权", "代挂", "脚本代刷", "爬虫黑产",
    "一键端", "手工端", "服务端", "网页游戏", "页游", "游戏源码", "手游源码", "商业端", "传奇手游", "战神引擎", "白猪",
    # 灰黑产支付 / 裂变 / 赌博刷单
    "易支付", "免签支付", "第四方支付", "发卡网", "自助发卡", "跑分", "强制分享", "红包裂变",
    "赌博", "博彩", "刷单", "抢单", "银行卡", "身份证出售",
    # 盗版影视采集 / 商业破解安装包 / 擦边灰产
    "盗版", "破解版", "影视资源", "网盘影视", "苹果cms", "绿豆影视", "影视源码", "影视APP", "在线采集",
    "Adobe全家桶", "全家桶安装包", "撸门票", "撸包", "撸货", "花屏", "卡屏", "防非实时", "无人直播播剧",
    "盲盒交友", "男粉变现", "算命测算",
    # 站外导流
    "加微信", "加微", "加V", "加vx", "加QQ", "微信号", "vx:", "wx:", "二维码引流",
]
DEFAULT_YELLOW = [
    "网赚", "日入", "月入", "暴利", "无脑", "揭秘", "免授权", "破解", "躺赚", "副业赚钱",
    "稳赚", "日赚", "月赚", "零成本", "快速致富", "最低价", "全网最低", "绝对", "100%",
    "睡后收入", "喂饭级", "保姆级", "搞钱", "掘金", "月入过万", "月入十万",
    # 海外敏感大模型/平台品牌词在闲鱼虚拟类目极易触发 itemStatus=-9 静默屏蔽，自动脱敏为中性技术词
    "OpenAI", "ChatGPT", "GPT-4o", "GPT-4", "GPT4", "GPT-3.5", "GPT-3", "GPT3", "GPT",
    "Claude", "Anthropic", "Midjourney", "Sora", "Gemini",
    "TikTok", "YouTube", "Telegram", "WhatsApp",
]
DEFAULT_REPLACEMENTS: Dict[str, str] = {
    "网赚": "学习", "日入": "", "月入": "", "暴利": "", "无脑": "简单", "揭秘": "解析",
    "免授权": "", "破解": "研究", "躺赚": "", "副业赚钱": "技能学习", "稳赚": "", "日赚": "",
    "月赚": "", "零成本": "低成本", "快速致富": "", "最低价": "优惠", "全网最低": "优惠",
    "绝对": "", "100%": "", "睡后收入": "", "喂饭级": "详尽", "保姆级": "入门",
    "搞钱": "实操", "掘金": "实战", "月入过万": "", "月入十万": "",
    "OpenAI": "AI大模型", "ChatGPT": "智能对话", "GPT-4o": "智能模型", "GPT-4": "智能模型",
    "GPT4": "智能模型", "GPT-3.5": "智能模型", "GPT-3": "智能模型", "GPT3": "智能模型", "GPT": "AI智能",
    "Claude": "智能助手", "Anthropic": "大模型", "Midjourney": "AI绘图", "Sora": "AI视频", "Gemini": "AI助手",
    "TikTok": "海外短视频", "YouTube": "海外视频", "Telegram": "即时通讯", "WhatsApp": "海外社交",
}

_PURE_ASCII_RE = re.compile(r"^[A-Za-z0-9:._+-]+$")


@dataclass
class ComplianceReport:
    risk_level: str = "GREEN"  # GREEN / YELLOW / RED
    hits: List[Dict[str, str]] = field(default_factory=list)
    mode: str = "strict"

    @property
    def red_hits(self) -> List[str]:
        return [h["word"] for h in self.hits if h["level"] == "RED"]

    @property
    def yellow_hits(self) -> List[str]:
        return [h["word"] for h in self.hits if h["level"] == "YELLOW"]

    @property
    def blocked(self) -> bool:
        return self.mode == "strict" and self.risk_level == "RED"

    def to_dict(self) -> Dict[str, object]:
        return {"risk_level": self.risk_level, "hits": self.hits}


class ComplianceChecker:
    def __init__(
        self,
        red: Optional[List[str]] = None,
        yellow: Optional[List[str]] = None,
        replacements: Optional[Dict[str, str]] = None,
    ):
        self.red = list(red if red is not None else DEFAULT_RED)
        self.yellow = list(yellow if yellow is not None else DEFAULT_YELLOW)
        self.replacements = dict(replacements if replacements is not None else DEFAULT_REPLACEMENTS)

    @classmethod
    def from_settings(cls, db=None) -> "ComplianceChecker":
        """读取 global_config.yml 与 system_settings 中的自定义词库，增量合并到默认词库。"""
        checker = cls()
        sources = []
        try:
            from app.config import config
            file_cfg = config.get("COMPLIANCE") or {}
            if isinstance(file_cfg, dict):
                sources.append(file_cfg)
        except Exception:
            pass
        if db is not None:
            try:
                raw = db.get_system_setting("compliance_wordlist")
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        sources.append(parsed)
            except Exception:
                pass
        for cfg in sources:
            for w in cfg.get("red", []) or []:
                w_str = str(w).strip()
                if w_str and w_str not in checker.red:
                    checker.red.append(w_str)
            for w in cfg.get("yellow", []) or []:
                w_str = str(w).strip()
                if w_str and w_str not in checker.yellow:
                    checker.yellow.append(w_str)
            for k, v in (cfg.get("replacements") or {}).items():
                if str(k).strip():
                    checker.replacements[str(k).strip()] = str(v or "")
        return checker

    @staticmethod
    def get_custom_wordlist(db) -> Dict[str, object]:
        raw = db.get_system_setting("compliance_wordlist") if db else None
        custom = {"red": [], "yellow": [], "replacements": {}}
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    custom = {
                        "red": [str(x).strip() for x in (parsed.get("red") or []) if str(x).strip()],
                        "yellow": [str(x).strip() for x in (parsed.get("yellow") or []) if str(x).strip()],
                        "replacements": {
                            str(k).strip(): str(v or "")
                            for k, v in (parsed.get("replacements") or {}).items()
                            if str(k).strip()
                        },
                    }
            except Exception:
                pass
        return {
            "custom": custom,
            "builtin_counts": {
                "red": len(DEFAULT_RED),
                "yellow": len(DEFAULT_YELLOW),
                "replacements": len(DEFAULT_REPLACEMENTS),
            },
        }

    @staticmethod
    def save_custom_wordlist(db, red: List[str], yellow: List[str], replacements: Dict[str, str]) -> Dict[str, object]:
        payload = {
            "red": [str(x).strip() for x in (red or []) if str(x).strip()],
            "yellow": [str(x).strip() for x in (yellow or []) if str(x).strip()],
            "replacements": {
                str(k).strip(): str(v or "")
                for k, v in (replacements or {}).items()
                if str(k).strip()
            },
        }
        db.set_system_setting("compliance_wordlist", json.dumps(payload, ensure_ascii=False), "自定义合规词库")
        return payload

    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"\s+", "", (text or "")).lower()

    @classmethod
    def _matches_word(cls, word: str, raw_joined: str, norm_blob: str) -> bool:
        w = (word or "").strip()
        if not w:
            return False
        # 纯英文/数字短词（如 ICO、USDT、OTC）使用 ASCII 词边界匹配，避免误伤 AIContentSummary 等正常英文单词，
        # 同时依然能精准命中「虚拟币ico众筹」「撸USDT」等中英混排文本。
        if _PURE_ASCII_RE.match(w):
            left = r"(?<![A-Za-z0-9])" if w[0].isalnum() else ""
            right = r"(?![A-Za-z0-9])" if w[-1].isalnum() else ""
            return bool(re.search(f"{left}{re.escape(w)}{right}", raw_joined, flags=re.IGNORECASE))
        nw = cls._norm(w)
        return bool(nw and nw in norm_blob)

    def check(self, *texts: str, mode: str = "strict") -> ComplianceReport:
        mode = mode if mode in COMPLIANCE_MODES else "strict"
        report = ComplianceReport(mode=mode)
        if mode == "off":
            return report
        raw_joined = "\n".join(t for t in texts if t)
        norm_blob = self._norm(raw_joined)
        seen = set()
        for level, words in (("RED", self.red), ("YELLOW", self.yellow)):
            for w in words:
                key = (level, w.lower())
                if key in seen:
                    continue
                if self._matches_word(w, raw_joined, norm_blob):
                    seen.add(key)
                    report.hits.append({"word": w, "level": level})
        if report.red_hits:
            report.risk_level = "RED"
        elif report.yellow_hits:
            report.risk_level = "YELLOW"
        return report

    def sanitize(self, text: str) -> str:
        """用替换词典对黄线词脱敏（红线词不处理，由 strict 拦截）。"""
        out = text or ""
        for word in sorted(self.yellow, key=len, reverse=True):
            rep = self.replacements.get(word)
            if rep is None:
                continue
            if _PURE_ASCII_RE.match(word):
                left = r"(?<![A-Za-z0-9])" if word[0].isalnum() else ""
                right = r"(?![A-Za-z0-9])" if word[-1].isalnum() else ""
                out = re.sub(f"{left}{re.escape(word)}{right}", rep, out, flags=re.IGNORECASE)
            else:
                out = re.sub(re.escape(word), rep, out, flags=re.IGNORECASE)
        return re.sub(r"[ \t]{2,}", " ", out).strip()
