"""群聊实事模块（零重依赖，纯标准库 + 现有 web_search / brain）：
1. 每日游戏/科技/AI 精选简报（定时自动 + /简报 /早报 /资讯）
2. 每周白嫖喜加一与 Steam 史低播报（每周四晚自动 + /喜加一 /史低 /白嫖）
3. 群聊爬楼脱水总结（/总结 /爬楼）
4. 群友 Flag 记账本（/立flag /flag /完结flag）
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from config import BASE_DIR, settings
from dsh_bridge import ask_codebuddy
from memory import memory_store
from pet_engine import pet_engine
from web_search import web_search

logger = logging.getLogger("dafeiyu.brief")

BRIEF_STATE_PATH: Path = BASE_DIR / "state" / "practical_brief.json"
FLAGS_STATE_PATH: Path = BASE_DIR / "state" / "group_flags.json"

_state_lock = threading.Lock()
_flags_lock = threading.Lock()

_SENSITIVE_TERMS = (
    "政治", "时政", "政府", "选举", "领导人", "外交部", "战争", "导弹",
    "凶杀", "自杀", "涉黄", "赌博", "网贷", "明星绯闻", "塌房",
)
_LINK_TAG_RE = re.compile(r"\s*⟨(https?://[^⟩\s]+)⟩\s*")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.is_file():
        return dict(default)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else dict(default)
    except Exception:
        return dict(default)


def _search_safe(query: str, timeout: float = 18.0, max_results: int = 4) -> str:
    box: dict[str, str] = {}

    def _run() -> None:
        try:
            box["text"] = web_search(query, max_results=max_results, with_url=True)
        except Exception as exc:
            box["err"] = str(exc)

    t = threading.Thread(target=_run, daemon=True, name="brief-search")
    t.start()
    t.join(timeout)
    if t.is_alive():
        logger.warning("📰 实事检索超时 %.0fs: %s", timeout, query)
        return ""
    if box.get("err"):
        logger.warning("📰 实事检索异常 (%s): %s", query, box["err"])
    return box.get("text") or ""


def _clean_output(text: str, max_len: int = 700) -> str:
    body = (text or "").replace("\r", "").strip()
    body = re.sub(r"\*\*(.+?)\*\*", r"\1", body)
    body = re.sub(r"(?m)^#{1,6}\s*", "", body)
    body = body.replace("`", "")
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return body[:max_len]


def _has_sensitive(text: str) -> bool:
    low = (text or "").lower()
    return any(term in low for term in _SENSITIVE_TERMS)


def _strip_link_tags(material: str) -> str:
    return _LINK_TAG_RE.sub("", material or "").strip()


def _use_codebuddy() -> bool:
    return (settings.BRIEF_WRITER or "codebuddy").strip().lower() == "codebuddy"


def _generate_text(
    brain,
    prompt: str,
    *,
    purpose: str,
    temperature: float = 0.35,
    max_tokens: int = 480,
) -> str:
    """默认走 CodeBuddy CLI（走订阅额度、可直接联网核实）；不可用/超时自动回退 DeepSeek。"""
    if _use_codebuddy():
        try:
            raw = ask_codebuddy(
                prompt,
                timeout=settings.BRIEF_WRITER_TIMEOUT,
                purpose=purpose,
            )
            if raw and raw.strip():
                logger.info("🤖 %s 由 CodeBuddy 生成完成（%d字）", purpose, len(raw))
                return raw.strip()
            logger.info("🤖 %s：CodeBuddy 未返回内容，自动回退 DeepSeek", purpose)
        except Exception as exc:
            logger.warning("🤖 %s：CodeBuddy 调用异常（%s），自动回退 DeepSeek", purpose, exc)

    if not settings.has_valid_api_key:
        return ""
    try:
        resp = brain._create(
            [{"role": "user", "content": prompt}],
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return (resp.choices[0].message.content or "").strip()
    except Exception as exc:
        logger.warning("📰 %s：DeepSeek 回退调用失败: %s", purpose, exc)
        return ""


# ----------------------------------------------------------------------
# 1. 每日游戏 / 科技 / AI 精选简报
# ----------------------------------------------------------------------

def build_daily_brief(brain, category: str = "all", manual: bool = False) -> str:
    """联网抓取近期真实游戏/科技/AI大新闻，默认交由 CodeBuddy 核实并提炼 3~4 条省流简报。"""
    use_cb = _use_codebuddy()
    if not use_cb and not settings.has_valid_api_key:
        return "还没配 DEEPSEEK_API_KEY，暂时拉不了简报。" if manual else ""
    if not use_cb and not settings.ENABLE_WEB_SEARCH:
        return "联网搜索未开启，拉不了最新资讯。" if manual else ""

    now = datetime.now()
    ym = f"{now.year}年{now.month}月"
    today_label = now.strftime("%m月%d日")
    cat = (category or "all").strip().lower()

    if cat in ("游戏", "game", "lol", "steam"):
        queries = [
            f"{ym} 游戏 大新闻 Steam 主机 发售 更新",
            f"{ym} 英雄联盟 版本更新 LPL 赛事 新闻",
        ]
        title = f"🎮 今日游戏速递（{today_label}）"
        focus = "游戏大新闻（Steam/主机大作动态、英雄联盟版本与赛事重点）"
    elif cat in ("科技", "ai", "tech", "数码"):
        queries = [
            f"{ym} AI 大模型 重磅 发布 开源 新闻",
            f"{ym} 科技 数码 硬件 芯片 新品 重大消息",
        ]
        title = f"💻 今日科技 / AI 速递（{today_label}）"
        focus = "AI 大模型、科技圈重磅发布与数码硬件大消息"
    else:
        queries = [
            f"{ym} AI 科技 大模型 重磅 新闻 发布",
            f"{ym} 游戏 Steam 英雄联盟 大事件 更新",
        ]
        title = f"📰 今日游戏 & 科技简报（{today_label}）"
        focus = "游戏圈与科技/AI 圈过去 24~48 小时真正有含金量的大消息"

    materials: list[str] = []
    if settings.ENABLE_WEB_SEARCH:
        for q in queries:
            res = _search_safe(q, timeout=18.0, max_results=4)
            if res and len(res) >= 40 and "未能" not in res:
                materials.append(f"【初搜：{q}】\n{_strip_link_tags(res)[:1600]}")

    if not materials and not use_cb:
        return "刚才联网没抓到够硬的新消息，过会儿再试。" if manual else ""

    joined = "\n\n".join(materials)[:3600] if materials else "（初搜未返回结果，请直接联网搜索最新资讯）"
    cb_hint = (
        "你具备联网检索能力：请优先核实下面初搜资料，如信息不足或不够新，直接联网补充最新事实；"
        "不要读写任何本地文件，直接输出最终简报正文。\n"
        if use_cb
        else ""
    )
    prompt = (
        f"你是微信群里的「{settings.BOT_NAME}」，帮群友整理一份【{focus}】省流版。\n"
        f"今天是 {now.strftime('%Y-%m-%d')}。\n"
        f"{cb_hint}"
        f"【参考资料】\n{joined}\n\n"
        "整理要求：\n"
        "1. 只挑 3~4 条真正有信息量的大消息（新模型/降价/开源突破、重磅游戏发售/更新/赛事、硬核数码新品）；\n"
        "2. 严格基于真实查到的内容，绝不编造版本号、价格、日期或不存在的新闻；\n"
        "3. 每条用「• 标题：1~2句省流人话（可带一句简短犀利评价）」格式，每条不超过 55 字；\n"
        "4. 禁写零食吃喝、明星八卦、敏感时政、水文章；不要用 Markdown 粗体/标题/反引号；\n"
        "5. 如果确实没有够格的大新闻，只输出：NO_NEWS"
    )
    raw = _generate_text(brain, prompt, purpose="daily-brief", temperature=0.35, max_tokens=480)
    if not raw:
        return "生成简报时接口抽风了，稍后再试。" if manual else ""
    if "NO_NEWS" in raw.upper():
        return "今天网上暂时没刷到够格发群的硬核大新闻。" if manual else ""

    cleaned = _clean_output(raw, max_len=650)
    if not cleaned or _has_sensitive(cleaned):
        return ""
    return f"{title}\n{cleaned}"


# ----------------------------------------------------------------------
# 2. 每周白嫖喜加一 & Steam 史低
# ----------------------------------------------------------------------

def build_freebies_brief(brain, manual: bool = False) -> str:
    """检索本周 Epic 限免喜加一 + Steam 热门史低/免费领取（默认走 CodeBuddy）。"""
    use_cb = _use_codebuddy()
    if not use_cb and (not settings.has_valid_api_key or not settings.ENABLE_WEB_SEARCH):
        return "未开启联网搜索或未配置模型 Key，暂时查不了喜加一。" if manual else ""

    now = datetime.now()
    ym = f"{now.year}年{now.month}月"
    queries = [
        f"{ym} Epic 免费游戏 本周 喜加一 领取",
        f"{ym} Steam 史低 免费 喜加一 促销 推荐",
    ]
    materials: list[str] = []
    if settings.ENABLE_WEB_SEARCH:
        for q in queries:
            res = _search_safe(q, timeout=18.0, max_results=4)
            if res and len(res) >= 40 and "未能" not in res:
                materials.append(f"【初搜：{q}】\n{_strip_link_tags(res)[:1500]}")

    if not materials and not use_cb:
        return "刚才没搜到本周最新的限免/史低情报，稍后再试。" if manual else ""

    joined = "".join(materials)[:3200] if materials else "（初搜未返回结果，请直接联网搜索本周 Epic 限免与 Steam 史低）"
    cb_hint = (
        "你可以直接联网补充核实本周最新的 Epic 免费游戏与 Steam 史低；不要读写任何本地文件，直接输出正文。\n"
        if use_cb
        else ""
    )
    prompt = (
        f"你是微信群里的「{settings.BOT_NAME}」，帮群友整理本周「喜加一 / Steam 史低」省流清单。\n"
        f"今天是 {now.strftime('%Y-%m-%d')}。\n"
        f"{cb_hint}"
        f"【参考资料】\n{joined}\n\n"
        "要求：\n"
        "1. 挑出 2~4 个最值得领或最划算的游戏（优先本周 Epic 免费、Steam 限时免费、高口碑新史低）；\n"
        "2. 每条写清：游戏名 + 平台（Epic免费 / Steam史低价）+ 一句话评价（值不值得入库/啥类型）；\n"
        "3. 严格依据真实信息，没写价格或截止时间就别瞎编；\n"
        "4. 纯文本微信口吻，每条用「• 」开头，不用 Markdown 粗体或代码块；\n"
        "5. 若确实查不到具体游戏名，只输出：NO_FREEBIES"
    )
    raw = _generate_text(brain, prompt, purpose="weekly-freebies", temperature=0.35, max_tokens=420)
    if not raw:
        return "查喜加一时接口抽风了。" if manual else ""
    if "NO_FREEBIES" in raw.upper():
        return "暂时没扒到本周确切的喜加一游戏名。" if manual else ""

    cleaned = _clean_output(raw, max_len=600)
    if not cleaned or _has_sensitive(cleaned):
        return ""
    return f"🎁 本周喜加一 & 史低速报（{now.strftime('%m月%d日')}）\n{cleaned}"


# ----------------------------------------------------------------------
# 定时自动触发器（供 bot_core 后台巡检调用，带落盘去重）
# ----------------------------------------------------------------------

def due_scheduled_kind(group_id: str, now: datetime | None = None) -> str:
    """检查当前时刻本群是否有到点的实事播报（'daily_brief' 或 'weekly_freebies'），无则返回空串。"""
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    iso_week = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"

    with _state_lock:
        state = _load_json(BRIEF_STATE_PATH, {"groups": {}})
        gstate = state.setdefault("groups", {}).get(group_id) or {}

        # 1) 每日游戏/科技简报（默认 19:30 ~ 21:30 窗口内触发一次）
        if settings.ENABLE_DAILY_BRIEF and gstate.get("daily_date") != today:
            cur_min = now.hour * 60 + now.minute
            target_min = settings.DAILY_BRIEF_HOUR * 60 + settings.DAILY_BRIEF_MINUTE
            if target_min <= cur_min <= target_min + 120:
                return "daily_brief"

        # 2) 每周四晚 20:30 ~ 22:30 喜加一播报（Epic 限免刷新后）
        if (
            settings.ENABLE_WEEKLY_FREEBIES
            and now.weekday() == 3
            and gstate.get("freebies_week") != iso_week
        ):
            cur_min = now.hour * 60 + now.minute
            if 20 * 60 + 30 <= cur_min <= 22 * 60 + 30:
                return "weekly_freebies"
    return ""


def mark_scheduled_done(group_id: str, kind: str, now: datetime | None = None) -> None:
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    iso_week = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
    with _state_lock:
        state = _load_json(BRIEF_STATE_PATH, {"groups": {}})
        gstate = state.setdefault("groups", {}).setdefault(group_id, {})
        if kind == "daily_brief":
            gstate["daily_date"] = today
        elif kind == "weekly_freebies":
            gstate["freebies_week"] = iso_week
        gstate["updated_at"] = time.time()
        _atomic_write_json(BRIEF_STATE_PATH, state)


# ----------------------------------------------------------------------
# 3. 群聊爬楼脱水总结（/总结 /爬楼）
# ----------------------------------------------------------------------

def summarize_group_chat(brain, group_id: str, limit: int = 120) -> str:
    """读取本群最近 N 条聊天记录，提炼一份给没看群的群友的爬楼省流摘要（默认走 CodeBuddy）。"""
    if not _use_codebuddy() and not settings.has_valid_api_key:
        return "还没配模型 Key，暂时做不了爬楼总结。"
    cap = max(20, min(300, int(limit or 120)))
    rows = pet_engine.get_recent_history(group_id, limit=cap)
    lines: list[str] = []
    for r in rows:
        body = " ".join(str(r.get("content") or "").split())
        if not body or body.startswith(("/总结", "/爬楼", "/简报", "/状态", "/帮助")):
            continue
        who = settings.BOT_NAME if r.get("role") == "assistant" else (r.get("sender") or "群友")
        ts = float(r.get("created_ts") or 0)
        t_str = datetime.fromtimestamp(ts).strftime("%H:%M") if ts else ""
        lines.append(f"{t_str} [{who}]: {body[:100]}")

    if len(lines) < 5:
        return "最近群里没几条消息，不用爬楼，翻两下就看完了。"

    transcript = "\n".join(lines[-cap:])[:4200]
    prompt = (
        f"你是微信群里的「{settings.BOT_NAME}」，帮错过群聊的群友做一份「爬楼省流总结」。\n"
        f"【最近 {len(lines)} 条群聊记录】\n{transcript}\n\n"
        "请用简洁利落的纯文本（禁用 Markdown 粗体/标题/代码块，不要读写任何本地文件）输出：\n"
        "1. 聊了哪几件核心话题（2~4 条，用「• 」开头，每条一句话讲清结论或进展）；\n"
        "2. 如果有人约局、定了正事、或立了 flag，单独拎一句出来；没有就跳过；\n"
        "3. 最后加一句简短犀利的高光吐槽收尾。\n"
        "全文控制在 260 字以内，别编造记录里没有的事。"
    )
    raw = _generate_text(brain, prompt, purpose="chat-summary", temperature=0.4, max_tokens=420)
    if not raw:
        return "总结接口抽风了，稍后再试。"

    cleaned = _clean_output(raw, max_len=550)
    if not cleaned:
        return "这波聊天太碎了，没提炼出啥正经话题。"
    return f"📋 爬楼省流（最近 {len(lines)} 条）\n{cleaned}"


# ----------------------------------------------------------------------
# 4. 群友 Flag 记账本（/立flag /flag /完结flag）
# ----------------------------------------------------------------------

def add_flag(group_id: str, sender: str, content: str) -> tuple[bool, str]:
    clean = " ".join((content or "").split()).strip()[:120]
    if len(clean) < 2:
        return False, "Flag 内容太短了，写具体点（比如：`/立flag 这周上钻石不然发红包`）"

    fid = uuid.uuid4().hex[:4]
    day = datetime.now().strftime("%Y-%m-%d")
    entry = {
        "id": fid,
        "sender": sender,
        "content": clean,
        "created_day": day,
        "created_ts": time.time(),
        "status": "open",
    }
    with _flags_lock:
        state = _load_json(FLAGS_STATE_PATH, {"groups": {}})
        items = state.setdefault("groups", {}).setdefault(group_id, [])
        items.append(entry)
        state["groups"][group_id] = items[-40:]
        _atomic_write_json(FLAGS_STATE_PATH, state)

    try:
        memory_store.remember(
            text=f"{sender} 立下flag（{day}）：{clean}",
            level="important",
            tags=[sender, "flag"],
            source="owner",
            group_id=group_id,
            raw=clean,
        )
    except Exception:
        pass
    return True, f"🚩 已记账（#{fid}）：{sender} 立下 flag「{clean}」，等着验收！"


def list_flags(group_id: str, include_done: bool = False) -> str:
    with _flags_lock:
        state = _load_json(FLAGS_STATE_PATH, {"groups": {}})
        items = list(state.get("groups", {}).get(group_id) or [])
    if not include_done:
        items = [it for it in items if it.get("status", "open") == "open"]
    if not items:
        return "🚩 本群目前还没有立下的 Flag，发 `/立flag 内容` 开始立誓！"
    lines = ["🚩 【本群 Flag 公开账本】"]
    for it in items[-12:]:
        mark = "✅" if it.get("status") == "done" else ("💥" if it.get("status") == "failed" else "⏳")
        lines.append(
            f"• #{it['id']} {mark} [{it.get('created_day', '')}] {it.get('sender', '群友')}：{it.get('content', '')}"
        )
    lines.append("发 `/完结flag 编号`（或 `/翻车flag 编号`）可销账。")
    return "\n".join(lines)


def resolve_flag(group_id: str, flag_id: str, outcome: str = "done") -> tuple[bool, str]:
    fid = (flag_id or "").strip().lstrip("#").lower()
    if not fid:
        return False, "请带上编号，先发 `/flag` 看编号。"
    with _flags_lock:
        state = _load_json(FLAGS_STATE_PATH, {"groups": {}})
        items = state.get("groups", {}).get(group_id) or []
        for it in items:
            if str(it.get("id") or "").lower() == fid:
                it["status"] = "failed" if outcome == "failed" else "done"
                it["resolved_day"] = datetime.now().strftime("%Y-%m-%d")
                _atomic_write_json(FLAGS_STATE_PATH, state)
                verb = "已认证翻车 💥" if outcome == "failed" else "已认证达成 ✅"
                return True, f"🚩 #{fid}（{it.get('sender')}：{it.get('content')}）{verb}"
    return False, f"没找到编号 #{fid} 的 Flag，先发 `/flag` 查一下。"
