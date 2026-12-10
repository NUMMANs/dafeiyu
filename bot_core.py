import difflib
import logging
import json
import random
import re
import threading
import time
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from agent_tools import (
    is_owner,
    open_url_or_app,
    read_local_file,
    run_shell,
    send_existing_file,
    write_local_file,
)
from brain import UNDECODABLE_IMAGE_NOTE, brain, is_undecodable_image, split_human_bubbles
from config import BASE_DIR, settings, DATA_DIR
import daily_life
from dsh_bridge import is_dsh_available, list_dsh_jobs, submit_dsh_job
from image_fetcher import download_image_url, search_and_download_image
import link_reader
from memory import estimate_tokens, memory_store
import metrics
from persona_runtime import emotion_sm, heartflow, slang_book
from pet_engine import SOURCE_COMMAND, PetStatus, pet_engine, progress_bar
from roles.build_card import get_active_persona, get_evolutions, list_personas, set_active_persona
from safety_guard import (
    assess_danger,
    cancel_pending_action,
    list_pending_actions,
    pop_pending_action,
    stage_pending_action,
)
from scheduler import scheduler
import tuning
from self_ops import git_pull_and_check, request_restart, self_edit_code
from sticker_manager import is_local_custom, sticker_manager
import practical_brief
import voice_tts

logger = logging.getLogger(__name__)


# ⚠️ 2026-11-25 起 L1 硬触发只认 @ 唤名，以下三张词表已不参与唤醒判定。
# 保留是为了随时可恢复（在 _is_triggered 里加回对应判定即可），不是死配置。
# 英雄联盟 / 游戏话题词表
LOL_KEYWORDS = (
    "lol", "英雄联盟", "联盟", "排位", "大乱斗", "海斗", "海克斯", "极地大乱斗",
    "云顶", "金铲铲", "峡谷", "召唤师峡谷", "上单", "打野", "中单", "下路", "辅助",
    "adc", "ad", "ap", "开黑", "五排", "双排", "单排", "掉分", "上分", "连跪", "连胜",
    "战绩", "kda", "出装", "符文", "天赋", "对线", "打团", "五杀", "掌盟", "补刀",
    "ban", "bp", "黑铁", "青铜", "白银", "黄金", "铂金", "翡翠", "钻石", "大师", "王者",
    "lpl", "lck", "msi", "s赛", "faker", "uzi", "theshy", "bin", "knight",
    "亚索", "劫", "盲僧", "剑圣", "提莫", "诺手", "剑魔", "卡莎", "ez", "vn", "锤石", "机器人",
)


QUESTION_CUES = (
    "怎么", "咋办", "咋弄", "咋样", "为啥", "为什么", "什么意思", "是什么", "是啥",
    "哪个好", "推荐", "区别", "原理", "报错", "怎么办", "怎么解决", "多少钱",
    "有必要", "好玩吗", "值得", "氪吗", "肝吗", "怎么选", "哪款", "有人知道",
    "谁知道", "请问", "教程", "攻略", "怎么买", "怎么用", "怎么装", "为啥会",
    "是什么意思", "怎么回事", "哪里下", "在哪下",
)

# 排除纯熟人之间约饭/买票/问行程的私人对话，避免助理乱插嘴
PRIVATE_LOGISTICS_CUES = (
    "回家", "买票", "候补", "转车", "出去玩", "值班", "请假", "打电话",
    "今晚怎么说", "老地方", "几点去", "哪天吃饭", "咱几个", "咱4个", "咱两",
)


# 【已停用】原用于"没叫名字但含你/他/她/它 就去做上下文判定"。
# 2026-11-25 起 L2 只看"我发言后 5 条内"，不再用代词作为进入判定条件。
# 保留词表是为了需要时能快速恢复；"谁在跟谁说话"现在交给判定提示词自己读上下文。
ABOUT_ME_CUES = (
    "你", "他", "它", "她", "这鱼", "那鱼", "机器人", "ai", "小号", "头像", "换了", "大肥鱼",
)


# 派活前最后一道硬拦：小 LLM 偶尔会把「改大肥鱼自己」也当成活派出去。
# 提示词里已写死这条基线，但 2026-11-26 仍发生了一次，所以不能只靠模型自觉。
_SELF_MODIFY_RE = re.compile(
    r"(dafeiyu-wechat-bot|大肥鱼(?:的)?(?:项目|代码|源码|人格|人设|配置|程序)|"
    r"(?:roles[/\\])?大肥鱼\.(?:人格|操作)\.md|"
    r"(?:bot_core|brain|memory|watchdog|self_ops|config)\.py|项目目录)"
)
_SELF_MODIFY_ACT_RE = re.compile(r"(改|修改|编辑|重构|修复|优化|删|替换|更新|调整|重写)")


def looks_like_self_modify(task: str) -> bool:
    """任务是不是在动大肥鱼自己的项目/人格/源码。

    只拦「明确指向本项目」且带改动动作的组合；「帮我写个脚本」这类正常派活不受影响。
    """
    body = (task or "").strip()
    if not body:
        return False
    return bool(_SELF_MODIFY_RE.search(body) and _SELF_MODIFY_ACT_RE.search(body))


def humanize_job_announcement(text: str, limit: int = 120) -> str:
    """把后台任务播报压成群聊该有的长度，顺手把「机械味」清干净。

    2026-11-26 复盘：模型把 575/800 字的报告连列点和 Windows 路径一起贴进群。
    2026-11-27：`format_job_delivery` 的兜底文本也走这里，所以它得能处理
    「1. 新建 C:\\a\\b.md 2. 改配置 3. 跑测试」这种摘要原文。
    处理顺序：换行还原成句子边界 → 去 markdown/标题 → 编号与列点 → 路径 → 按句截断。
    报告全文仍然走 txt 附件，群里只留能读懂的那一两句。
    """
    body = (text or "").replace("\r", "")
    if not body.strip():
        return ""
    # markdown 表格整行丢掉：竖线拼进群聊只会变成「项 值 a 1」这种乱码
    body = re.sub(r"(?m)^\s*\|.*\|\s*$", "", body)
    # 换行先变句号：列点各自成句，不会粘成一长串
    body = re.sub(r"\n+", "。", body)
    body = re.sub(r"(?:^|。)\s*#{1,6}\s*", "。", body)          # markdown 标题
    body = re.sub(r"\*{1,3}|`{1,3}", "", body)                  # 粗体/斜体/反引号（下划线留着，任务号里有）
    body = re.sub(r"\|", " ", body)                            # 残留竖线
    body = re.sub(                                              # 行首编号 1. 2) （3） ①
        r"(?:^|。)\s*(?:\d{1,2}[.、)）]|[（(]\d{1,2}[)）]|[①-⑳])\s*", "。", body
    )
    body = re.sub(r"\s\d{1,2}[.、)]\s+", "。", body)            # 同一行里的 1. xx 2. yy
    body = re.sub(r"(?:^|。)\s*[-*•·]\s+", "。", body)          # 行首列点
    body = re.sub(r"[A-Za-z]:[\\/][^\s，。；、）」'\"】]*", "文件", body)  # C:\ 与 C:/
    body = re.sub(                                              # 相对路径 data/docs/x.md
        r"(?:[\w\u4e00-\u9fa5.()（）-]+/)+[\w\u4e00-\u9fa5.()（）-]+\."
        r"(?:md|txt|py|json|csv|xlsx?|docx?|pdf|pptx?|png|jpe?g|webp|gif|zip|html?|ya?ml|log|sql|svg)\b",
        "文件",
        body,
    )
    body = re.sub(r"\s+", " ", body)
    body = re.sub(r"[：:]\s*(?=[。，、；])", "", body)          # 「理了一遍：。」这种断头
    body = re.sub(r"[。；;]{2,}", "。", body)
    body = re.sub(r"([。！？!?；;])[，、]+", r"\1", body)
    body = re.sub(r"[，、]{2,}", "，", body)
    body = re.sub(r" +文件", "文件", body)
    body = re.sub(r"^[。，、；：\s]+", "", body).strip()
    if not body:
        return ""
    if body[-1] not in "。！？!?…":
        body += "。"
    if len(body) <= limit:
        return body
    # 按句号/分号切，凑够半条再看下一句放不放得下，避免只剩一句干巴巴的「做完了」
    out = ""
    for part in re.split(r"(?<=[。！？!?；;])", body):
        part = part.strip()
        if not part:
            continue
        if len(out) + len(part) > limit:
            break
        out += part
        if len(out) >= max(40, limit // 2):
            break
    out = out.strip().rstrip("，、；： ")
    if not out:
        return body[: limit - 1].rstrip("，、；： ") + "…"
    return out


def _norm_for_dup(text: str) -> str:
    """复读比对用的归一化：去掉空白、标点、emoji，只留字和数字。

    「笑死，这也太离谱了」和「笑死 这也太离谱了！」算同一句。
    """
    return re.sub(r"[\s\W_]+", "", text or "", flags=re.UNICODE)


@dataclass
class BotResponse:
    should_reply: bool
    text: str = ""
    bubbles: list[str] = field(default_factory=list)
    sticker_path: Path | None = None
    sticker_url: str | None = None
    # 需要以「文件」形式发到群里的附件（如每日统计 txt），与 sticker_path 互不影响
    file_path: Path | None = None
    mood: str = "happy"
    status: PetStatus | None = None
    voice_pending: Future[tuple[Path | None, str]] | None = None
    voice_only: bool = False
    # 适配器发送前还要装模作样「打一会儿字」的秒数。走停顿/去抖路径的回复不在
    # 消息到达当下发送，适配器那一侧的耗时算不出来，由 bot_core 把该等的时间带过来。
    lead_delay_hint: float = 0.0

    def get_bubbles(self) -> list[str]:
        if self.voice_only and (self.file_path is not None or self.voice_pending is not None):
            return []
        if self.bubbles:
            return self.bubbles
        if not self.text:
            return []
        # 没显式给气泡的（定时任务、任务播报、模板话术）也走一遍拆分：
        # 以前这里直接 return [self.text]，一段两百字的话就这么整条发出去了。
        return split_human_bubbles(self.text)

    def add_voice(self, *, deferred: bool = False) -> None:
        if deferred:
            self.voice_pending = voice_tts.submit_speech(self.text)
        else:
            self.file_path, _ = voice_tts.synthesize_speech(self.text)

    def resolve_voice(self) -> None:
        if self.voice_pending is not None:
            try:
                self.file_path, _ = self.voice_pending.result()
            except CancelledError:
                pass
            finally:
                self.voice_pending = None


# 派活成功后先回一句占位（纯模板，不走模型、不写 L3）。
# 为什么用模板：这句话的作用只是告诉群里「收到了、在弄」，用模型反而多一次往返，
# 还容易跟人设语气跑偏；而且它不该进历史，否则以后每轮 L3 全量注入都会带上
# 「我答应了某件事」，模型会以为自己一直在等。
DISPATCH_ACKS = (
    "行，我瞅一眼，弄好了说",
    "等着，我看下这事儿",
    "稍等，我去翻一下",
    "我看看，别催",
    "行，这就去弄，一会儿给你结果",
)

# 「你刚干完的活」这条轮次提示保留多久（秒）。
# 太短接不上群友追问，太长每轮都往最后一条 user 里多塞一百来字、还容易让模型自己
# 反复提这件事。半小时够覆盖一轮追聊。
DSH_DONE_NOTE_TTL_SEC = 1800


def _execute_confirmed_action(group_id: str, sender: str, item: dict) -> tuple[str, Path | None]:
    action_type = str(item.get("action_type") or "")
    params = item.get("params") if isinstance(item.get("params"), dict) else {}
    code = str(item.get("code") or "")

    if action_type == "delegate_to_dsh":
        ok, payload = submit_dsh_job(
            group_id=group_id,
            sender=sender,
            task=str(params.get("task") or ""),
            session_id=str(params.get("session_id") or ""),
            workdir=str(params.get("workdir") or ""),
        )
        if ok and isinstance(payload, dict):
            sid_label = payload.get("session_id") or "新建会话（DSH 自动分配）"
            return (
                f"✅ 二次确认通过（`{code}`），已交给独立 DSH 后台开工！\n"
                f"• 任务号：`{payload['job_id']}`\n"
                f"• 会话ID：`{sid_label}`\n"
                f"做完会自动发回群里。",
                None,
            )
        return f"❌ 确认后派单失败（`{code}`）：{payload}", None

    if action_type == "run_shell":
        out = run_shell(str(params.get("command") or ""))
        return f"✅ 已确认执行命令（`{code}`）：\n{out}", None

    if action_type == "write_local_file":
        out = write_local_file(str(params.get("path") or ""), str(params.get("content") or ""))
        return f"✅ 已确认写入文件（`{code}`）：\n{out}", None

    if action_type == "read_local_file":
        out = read_local_file(str(params.get("path") or ""))
        return f"✅ 已确认读取文件（`{code}`）：\n{out}", None

    if action_type == "send_existing_file":
        fpath, out = send_existing_file(str(params.get("path") or ""))
        valid_path = fpath if (fpath and fpath.is_file() and fpath.stat().st_size > 0) else None
        return f"✅ 已确认发送文件（`{code}`）：{out}", valid_path

    if action_type == "open_url_or_app":
        out = open_url_or_app(str(params.get("target") or ""))
        return f"✅ 已确认打开目标（`{code}`）：{out}", None

    if action_type == "self_edit_code":
        out = self_edit_code(
            str(params.get("rel_path") or ""),
            str(params.get("target") or ""),
            str(params.get("replacement") or ""),
        )
        return f"✅ 已确认修改源码（`{code}`）：\n{out}", None

    return f"⚠️ 未知的待确认操作类型：{action_type}", None


IMAGE_QUESTION_WAIT_SEC = 4.0
IMAGE_DOWNLOAD_WAIT_SEC = 8.0
_IMAGE_REFERENCE = re.compile(r"看(?:看|下|一下)?(?:这|那)?(?:张)?(?:图|截图|照片)|按图|识图|[这那上前一]张(?:图|截图|照片)|图[里上中]")
_IMAGE_QUESTION = re.compile(
    _IMAGE_REFERENCE.pattern + r"|多少钱|什么价|啥价|值不值|能值多少|报价|什么配置|这[台套](?:电脑|配置)"
    r"|(?:这|那)[个台套张](?:咋样|怎么样|行不行|能不能|能打吗|带得动|哪[里儿]买)"
)
_IMAGE_ARTIFACT = re.compile(
    r"(?:生成|整理|做|导出|保存|输出|给我|发我|写成).{0,14}"
    r"(?:文档|文件|表格|清单|报告|Excel|CSV|PDF|Word|PPT)", re.I,
)


@dataclass
class PendingImageQuestion:
    texts: list[str]
    due: float
    defer_voice: bool
    allow_voice: bool
    downloading: bool = False


class DaFeiYuBotCore:
    """
    大肥鱼核心调度器：
    - 处理养成指令（/状态、/投喂、/摸鱼、/鱼塘榜、/帮助）
    - 处理群聊触发规则（@触发、图片自动锐评概率、发图后紧跟提问的上下文关联）
    - 调度 DeepSeek 多模态大脑 + 养成数值更新 + 表情包挑选
    """

    def __init__(self) -> None:
        # 缓存每个群最近 90 秒内群友发过的图片，解决“先发图、再 @大肥鱼 问这是啥”的微信常见场景
        self._recent_group_images: dict[tuple[str, str], tuple[Path, float]] = {}
        # 自主潜水插嘴 & 助理自动答疑冷却追踪
        self._unanswered_count: dict[str, int] = {}
        self._last_proactive_ts: dict[str, float] = {}
        self._last_assistant_ts: dict[str, float] = {}
        self._last_bot_reply_ts: dict[str, float] = {}
        self._last_group_activity_ts: dict[str, float] = {}
        # 「群里的人最后一次说话」——不含她自己发的简报/生活线播报。
        # 2026-12-10 复盘：19:34 那份简报把 _last_group_activity_ts 顶到 19:34:42，
        # 19:45:58「今晚有人吗」算出来的冷场只有 676 秒 < TOPIC_GAP_SEC(900)，
        # 兴趣判定门都没进——群里明明安静了半小时，是她自己的播报把静音计时清零了。
        # 兴趣判定只认人的动静，所以单独记一份。
        self._last_human_ts: dict[str, float] = {}
        # L2.5 冷场重开话题的「兴趣判定」：只靠 TOPIC_GAP_SEC 控频，不再有同群冷却/日上限
        # L2/L2.5 去抖队列：群里连续发言时先挂起，等停顿够久再判定（适配器每秒 pop 一次）
        self._pending_trigger: dict[str, dict] = {}
        self._pending_lock = threading.Lock()
        # 「开口前」短去抖：已判定要回、但先等一两秒，让同一口气的后续消息（尤其是图）
        # 并进这一轮再生成。和 _pending_trigger 的区别：那个定「要不要回」，这个定「什么时候回」。
        self._pending_replies: dict[str, dict] = {}
        self._pending_image_questions: dict[tuple[str, str], PendingImageQuestion] = {}
        self._last_hungry_bubble_ts: dict[str, float] = {}
        self._last_evening_bubble_date: dict[str, str] = {}
        # 夜间养护：日记按群算（每个群每天各写一条），巩固/备份全局每天只跑一次
        self._last_nightly_group_day: dict[str, str] = {}
        self._last_nightly_date: str = ""
        # 夜间养护进度落盘（进程重启后不重跑同一阶段，也给「外部写入 + 凌晨兜底」留凭据）
        self._nightly_state_path: Path = BASE_DIR / "state" / "nightly_state.json"
        self._last_metrics_date: str = ""
        # L3 会话层占用检查：每群每天 0 点后查一次
        self._last_l3_check_day: dict[str, str] = {}
        # 工具路由：正在后台跑 DSH 任务的群（群号 → {job_id, task, sender, since, deadline}）
        self._dsh_running: dict[str, dict] = {}
        # 链接理解：每群并发 1 个、同 URL 一段时间不重复读、忙时排队；
        # _link_decision 存「入口那次判定」，供 _compose_reply 复用，避免同一条消息判两次。
        self._link_limiter = link_reader.LinkLimiter(settings.TOOL_LINK_SEEN_TTL_SEC)
        self._link_decision: dict[str, tuple[str, dict, float]] = {}
        # 刚干完的后台活（群号 → {job_id, task, status, summary, artifacts, at}）。
        # 用来在后续几轮里给模型一个明确归属：这活是她自己干的，不是群友干的。
        self._dsh_done: dict[str, dict] = {}
        # 冷场找话题：后台搜索任务（群号 → {ts, ready, text, topic, mood}）与每群上次尝试时间。
        # 搜索+两次模型调用要十几秒，放后台线程跑，结果由 poll_topic_share 取回来在主循环里发。
        self._topic_jobs: dict[str, dict] = {}
        self._topic_lock = threading.Lock()
        self._last_topic_attempt_ts: dict[str, float] = {}
        # 最近一小时发出去的图（时间戳），用来压住"连着刷图"
        self._sticker_sent_ts: list[float] = []
        # 最近一小时因为「纯图」接话的时间戳：群友刷图时不能每张都点评
        self._image_roast_ts: list[float] = []
        # (群, 人) → 最近几张图的时间戳，判断「是不是在刷图」
        self._image_burst: dict[tuple[str, str], list[float]] = {}

    def _maybe_pick_sticker(
        self,
        mood: str,
        caption: str | None = None,
        keyword: str = "",
        local_only: bool = False,
    ) -> Path | None:
        return sticker_manager.pick_sticker(
            mood, caption=caption, keyword=keyword, local_only=local_only
        )

    def _sticker_quota_ok(self) -> bool:
        now = time.time()
        self._sticker_sent_ts = [t for t in self._sticker_sent_ts if now - t < 3600]
        cap = tuning.get_int("STICKER_MAX_PER_HOUR", settings.STICKER_MAX_PER_HOUR)
        return len(self._sticker_sent_ts) < cap

    def _ensure_group_baselines(self, group_id: str, now: float | None = None) -> None:
        """把「群里最后一次动静」「我最后一次说话」从聊天记录补回内存。

        2026-11-28 复盘：wxauto 一整天每 3~5 分钟重连一次，实例跟着重建，两个内存
        时间戳每次都被清零。冷场分享因此永远从「此刻」重新计时，全天 0 次触发；
        晚间问候那条更严重——`get(group_id, 0.0)` 默认 0，重启后直接当成「安静了 50 年」。
        聊天记录里的 created_ts 是持久化的，用它把基线补回来。
        """
        now = time.time() if now is None else now
        if not self._last_group_activity_ts.get(group_id):
            ts = pet_engine.last_message_ts(group_id)
            self._last_group_activity_ts[group_id] = ts or now
        if not self._last_human_ts.get(group_id):
            try:
                hts = pet_engine.last_message_ts(group_id, role="user")
            except TypeError:
                hts = 0
            if hts:
                self._last_human_ts[group_id] = hts
        if not self._last_bot_reply_ts.get(group_id):
            ts = pet_engine.last_message_ts(group_id, role="assistant")
            if ts:
                self._last_bot_reply_ts[group_id] = ts

    def _looks_like_repeat(
        self, group_id: str, text: str, *, window_sec: float = 2700.0, limit: int = 6
    ) -> str:
        """这句话是不是她刚说过（原样或只换了标点）。撞上了就返回那句原话，否则空串。

        2026-11-27 夜间复盘：同一句「咸蛋黄冰淇淋」在半小时里连发 4 遍。
        群友不会用同一句话回答四个不同的问题，宁可这一轮不开口。
        太短的（“哈哈哈”“就这”）不拦——那是口头禅，重复是正常的。
        """
        body = _norm_for_dup(text)
        if len(body) < 8:
            return ""
        now = time.time()
        for row in reversed(pet_engine.get_recent_history(group_id, limit=limit)):
            if (row.get("role") or "") != "assistant":
                continue
            created = float(row.get("created_ts") or 0)
            if created and (now - created) > window_sec:
                break
            prev_text = str(row.get("content") or "")
            prev = _norm_for_dup(prev_text)
            if len(prev) < 8:
                continue
            if prev == body or difflib.SequenceMatcher(None, prev, body).ratio() >= 0.9:
                return prev_text
        return ""

    def _guard_repeat(self, group_id: str, text: str) -> bool:
        """复读闸门：命中就记日志并返回 True（调用方据此不发）。"""
        hit = self._looks_like_repeat(group_id, text)
        if not hit:
            return False
        logger.info(
            "[%s] 🙅 这句刚说过，这轮不开口（避免复读）: %s ｜ 原话: %s",
            group_id,
            " ".join(text.split())[:40],
            " ".join(hit.split())[:40],
        )
        return True

    def _resolve_sticker(
        self,
        mood: str,
        keyword: str = "",
        caption: str | None = None,
        context: str = "",
    ) -> Path | None:
        """这一轮到底发不发图、发哪张、发之前过审核。

        曾经是按概率随手贴一张，跟回复内容没关系，还常贴出别人家角色——群里看到的
        「这谁发的图」就是这么来的。现在只有她自己写了 `[图:关键词]` 才发。

        审核分两档：本地定制图（她自己的形象 + 压字成品）是自己家的白名单资产，
        默认不再过视觉审核（STICKER_LOCAL_AUDIT_ON 可恢复）；网络抓图和偷来的群友图
        照旧严格审核，不合格直接丢，宁可不发。

        2026-11-30（晚）用户要求：**去掉自动补图**。没写 `[图:关键词]` 就是纯文字发出去，
        不再按概率替她补一张。原来的 auto 分支（STICKER_REPLY_PROB 抽签 + 45 字闸 +
        local_only 本地定制图）已整段删除，对应的 tuning 键也撤了——不要加回来。
        """
        keyword = (keyword or "").strip()
        if not keyword:
            return None
        if not self._sticker_quota_ok():
            logger.info(
                "🎭 想要图[%s]，但这一小时已经发够了 %d 张，跳过",
                keyword,
                tuning.get_int("STICKER_MAX_PER_HOUR", settings.STICKER_MAX_PER_HOUR),
            )
            return None
        path = self._maybe_pick_sticker(mood, caption=caption, keyword=keyword, local_only=False)
        if not path or not path.is_file():
            logger.info("🎭 想要图[%s]，没挑到合适的", keyword)
            return None
        trusted = is_local_custom(path)
        need_audit = settings.STICKER_AUDIT_ON and (not trusted or settings.STICKER_LOCAL_AUDIT_ON)
        if need_audit:
            ok, why = brain.audit_sticker(path, keyword=keyword, context=context)
            if not ok:
                logger.info("🎭 图没通过审核，这次不发 [%s]: %s", path.name, why)
                # 网络缓存里这张不合格，删掉免得下次又抽到它
                try:
                    if path.parent.name == "web_cache":
                        path.unlink(missing_ok=True)
                except OSError:
                    pass
                return None
        self._sticker_sent_ts.append(time.time())
        logger.info(
            "🎭 发图 [%s] 关键词=%s%s",
            path.name,
            keyword,
            "（本地定制，免审）" if trusted and not need_audit else "",
        )
        return path

    def is_quiet_hours(self) -> bool:
        """23:00 ~ 次日 08:00 默认静默睡觉，绝不半夜扰民"""
        hour = datetime.now().hour
        start = settings.QUIET_START_HOUR
        end = settings.QUIET_END_HOUR
        if start > end:
            return hour >= start or hour < end
        return start <= hour < end

    @staticmethod
    def _parse_hhmm(text: str) -> int | None:
        """「9:05」→ 545（当天第几分钟）。解析不了返回 None。"""
        m = re.match(r"^\s*(\d{1,2})\s*[:：]\s*(\d{1,2})\s*$", text or "")
        if not m:
            return None
        h, mi = int(m.group(1)), int(m.group(2))
        if not (0 <= h <= 24 and 0 <= mi < 60):
            return None
        return min(h, 24) * 60 + mi

    def _in_topic_window(self, now: float) -> bool:
        """冷场找话题只在她「醒着、群里也该有人」的时段发生。

        静默时段（QUIET 1:00~8:00）能挡住半夜，但挡不住 0:35 和 8:00:45 这种
        擦着边界的时间点——2026-11-29 复盘里那两条自言自语就是这么发出去的。
        这里给自主话题单独一条更窄的窗口（默认 9:00~23:30）。
        """
        spec = (settings.TOPIC_SHARE_ACTIVE_HOURS or "").strip()
        if not spec:
            return True
        parts = re.split(r"\s*[-~—]\s*", spec)
        if len(parts) != 2:
            return True
        start, end = self._parse_hhmm(parts[0]), self._parse_hhmm(parts[1])
        if start is None or end is None or start == end:
            return True
        t = datetime.fromtimestamp(now)
        cur = t.hour * 60 + t.minute
        if start < end:
            return start <= cur < end
        return cur >= start or cur < end

    def _topic_share_has_audience(self, group_id: str, now: float) -> bool:
        """最近两小时群里有没有人说过话。空屋子不发话题（0 表示不检查）。"""
        need = settings.TOPIC_SHARE_MIN_HUMANS_2H
        if need <= 0:
            return True
        humans = pet_engine.count_recent_messages(group_id, now - 7200, role="user")
        if humans < need:
            logger.info(
                "[%s] 🌐 群里近两小时只有 %d 条人话（要 %d 条），这会儿不自己找话题",
                group_id,
                humans,
                need,
            )
            return False
        return True

    def _is_lol_related(self, text: str) -> bool:
        """【已停用】原先用于"游戏话题 100% 必回"，现 L1 只认 @唤名，保留待恢复。"""
        low = text.lower()
        return any(kw in low for kw in LOL_KEYWORDS)

    def _is_answerable_question(self, group_id: str, text: str) -> bool:
        """
        【已停用】原先用于"群友有疑问就主动当助理回答"，现 L1 只认 @唤名，保留待恢复。
        """
        t = text.strip()
        if len(t) < 4:
            return False
        # 过滤纯熟人私人行程
        if any(p in t for p in PRIVATE_LOGISTICS_CUES):
            return False
        is_q = any(cue in t for cue in QUESTION_CUES) or (
            len(t) >= 6 and t.endswith(("?", "？", "吗", "嘛"))
        )
        return is_q

    def _name_prefixes(self) -> list[str]:
        """「以名字开头」判定用：机器人名 + 去掉 @ 的唤醒词。"""
        prefixes = [settings.BOT_NAME] + [k.lstrip("@") for k in settings.TRIGGER_KEYWORDS]
        return [p for p in prefixes if p]

    def _is_triggered(self, group_id: str, text: str, force_trigger: bool = False) -> bool:
        """
        群聊唤醒判定（L1 硬触发）：
        1. 文本里出现唤醒词（默认 `@大肥鱼`）；
        2. 文本以机器人名字开头（如「大肥鱼，BLG夺冠了」）——2026-11-25 新增，没 @ 也算叫我。

        2026-11-25 收紧说明：
        - 原先还会因「英雄联盟关键词」「任意答疑词（怎么/为什么/推荐…）」自动接话，
          这两个条件已下线，对应常量 LOL_KEYWORDS / QUESTION_CUES 保留但不再参与判定。
        - 群内快捷指令（/状态 /投喂 /搜图 …）在 handle_message 第 3 步就由
          _handle_command 处理并直接返回，不依赖本函数的 "/" 前缀判定。
        """
        if force_trigger or not settings.GROUP_AT_ONLY:
            return True
        probe = text.strip()
        if not probe:
            return False
        low = probe.lower()
        if any(kw.lower() in low for kw in settings.TRIGGER_KEYWORDS):
            return True
        # 以名字开头：微信里很多人习惯直接「大肥鱼，xxx」不带 @
        return any(probe.startswith(p) for p in self._name_prefixes())

    def _strip_trigger(self, text: str) -> str:
        """去掉唤醒词本体、开头的名字称呼，以及微信 @ 之后紧跟的窄空格 U+2005 / 全角空格。"""
        cleaned = text
        for kw in settings.TRIGGER_KEYWORDS:
            cleaned = cleaned.replace(kw, "")
        cleaned = cleaned.lstrip()
        # 没 @ 但以名字开头时同样剥掉，避免 prompt 里重复一句「大肥鱼」
        for prefix in sorted(self._name_prefixes(), key=len, reverse=True):
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix):]
                break
        return cleaned.strip(" \u2005\u3000\t\r\n,，:：!！@")

    def _followup_gate(
        self,
        group_id: str,
        text: str,
        quoted_sender: str = "",
        max_turns: int = 5,
    ) -> tuple[bool, bool]:
        """
        L2 轻量闸门（不调模型，纯本地判断），供去抖入队时使用。

        返回 (是否值得进入追认判定, 是否命中「引用我」零成本快路)。
        设计要点：
        - 取消原 120 秒时间窗，改为"按条数"推进：我发言后最多再看 5 条，第 6 条起不再判定。
          好处是成本有上界——每次我开口最多换来 5 次判定，不会无限膨胀。
        - 引用我的消息是强信号，直接唤醒，不需要模型也不需要去抖。
        """
        body = (text or "").strip()
        if len(body) < 2:
            return False, False

        # 快路 1：引用的是我的消息，必是在跟我说话（群昵称常带后缀，用包含匹配）
        quoted = (quoted_sender or "").strip()
        if quoted and settings.BOT_NAME and settings.BOT_NAME in quoted:
            return True, True

        recent = pet_engine.get_recent_history(group_id, limit=max_turns + 8)
        # 第 1 步就已把当前这条写进历史，这里剔除，避免拿自己当上下文
        if recent and (recent[-1].get("content") or "").strip() == body:
            recent = recent[:-1]

        last_asst_idx = -1
        for idx in range(len(recent) - 1, -1, -1):
            if recent[idx].get("role") == "assistant":
                last_asst_idx = idx
                break
        if last_asst_idx < 0:
            return False, False  # 我从没在这个群说过话，无从"追认"

        window = recent[last_asst_idx:]
        turns_after = sum(1 for m in window[1:] if m.get("role") != "assistant")
        if turns_after >= max_turns:
            return False, False  # 超出 5 条窗口，交回潜水逻辑

        # 追认必须有时间上的连贯性：我二十多分钟前随口一句，现在这句不可能是「接我话」。
        # 不加这条限制时，只要我发过一次言、后面又没攒满 5 条，L2 就会长期霸占判定机会，
        # 冷场后重新起的话题（本该走 L2.5 兴趣判定）永远轮不到 —— 2026-11-25 实测：
        # 20:52 大肥鱼发言，21:16:59 群友隔 23 分钟开话题，L2 抢走判定返回 NO，L2.5 一次没跑。
        asst_ts = float(recent[last_asst_idx].get("created_ts") or 0.0)
        followup_window = tuning.get_int("FOLLOWUP_WINDOW_SEC", settings.FOLLOWUP_WINDOW_SEC)
        if asst_ts and (time.time() - asst_ts) > followup_window:
            return False, False

        return True, False

    def _followup_judge(self, group_id: str, sender: str, text: str, max_turns: int = 5) -> bool:
        """
        L2 正式判定：用「此刻」的历史重建窗口再调模型。

        停顿后执行的好处：连续发言的几句都已经落库，模型看到的是完整的一波对话，
        而不是第一条刚说完就急着判断。
        """
        body = (text or "").strip()
        if not body:
            return False

        recent = pet_engine.get_recent_history(group_id, limit=max_turns + 12)
        if recent and (recent[-1].get("content") or "").strip() == body:
            recent = recent[:-1]

        last_asst_idx = -1
        for idx in range(len(recent) - 1, -1, -1):
            if recent[idx].get("role") == "assistant":
                last_asst_idx = idx
                break
        if last_asst_idx < 0:
            return False

        window = recent[last_asst_idx:]
        # L1 已确认没 @ 我，此时文本里出现 @ 只可能是 @ 了别人
        verdict = brain.is_talking_to_or_about_me(
            sender=sender,
            text=body,
            recent_history=window,
            at_others="@" in body,
        )
        metrics.record("l2", group_id, verdict)
        return verdict

    # 约局喊话天生很短：「有无lol」「上号不」「几黑」「来不来」。按「至少 6 个字」一刀切，
    # 它们会和「在吗」「哈哈哈」一起被当没话题量挡掉——可这恰好是她兴趣区第一条
    # （「约局喊上号、问今晚玩什么」）。2026-12-04 22:19 Caigou「有无lol」只有 5 个字，
    # 门都没进，她自己一句没接，群里就此开了 LoL 局。只放行带明确约局词的短句。
    _SHORT_CALL_RE = re.compile(
        r"(开黑|上号|几黑|来不来|来不|有人(吗|么|不)|谁(玩|来|上)|打两把|冲不冲|一起玩|缺人|队伍缺|"
        r"有无\s*(lol|英雄联盟|王者|瓦|cs|dota)|lol\s*(有无|来|走|吗)|上号吗|"
        r"今晚(怎么说|咋说|几点|有局|有人)|几点(开|上|打)|几个人|咋说|"
        # 2026-12-10：21:49 MinIon「你们在玩啥」只有 5 个字，一条好好的组局问句被
        # 「≥6 字才算话题」挡在门外，那晚群里真去开 apex 了她全程没出声。
        r"玩(啥|什么|会儿|一会)|在玩|开一局|来一把|打一把)",
        re.I,
    )

    @staticmethod
    def _topic_probe_ok(text: str) -> bool:
        """一句话够不够格当「话题锚点」：非指令、非原始 XML、有基本话题量。"""
        body = (text or "").strip()
        if len(body) < 6:
            # 「在吗」「哈哈哈」这种没有话题量；但短约局句要放行（见 _SHORT_CALL_RE）
            if len(body) < 2 or not DaFeiYuBotCore._SHORT_CALL_RE.search(body):
                return False
        if body.startswith("/"):
            return False  # 未识别的指令，不是话题
        if body.startswith("<"):
            return False  # 适配器偶尔漏出的原始 XML 消息体
        # 至少要有两个汉字，过滤 wxid、纯表情、纯数字
        return sum(1 for ch in body if "\u4e00" <= ch <= "\u9fff") >= 2

    @staticmethod
    def _burst_item_ok(text: str) -> bool:
        """一句话能不能并进「这一波的合并探针」（比话题锚点宽松，只挡明显无意义的）。"""
        body = (text or "").strip()
        if not body or body.startswith("/") or body.startswith("<"):
            return False
        return sum(1 for ch in body if "\u4e00" <= ch <= "\u9fff") >= 1

    def _interest_gate(
        self,
        group_id: str,
        text: str,
        now: float,
        prev_activity_ts: float,
    ) -> tuple[bool, str]:
        """
        L2.5 规则闸门（不调模型）：判断这条消息是不是「冷场后重新开启的话题」。

        2026-11-25 调整：
        - 取消「含 @ 就不判」：@ 别人也照常送判定（用户要求），交给判定器看话题本身；
        - 取消「以名字开头就不判」：L1 已把「以名字开头」改成强制唤醒，走不到这里；
        - 取消同群冷却与每日上限：连发去抖已经能约束频率，用户要求只保留 TOPIC_GAP_SEC。

        返回 (是否值得送判定, 冷场时长的人类可读描述)。
        """
        if not settings.ENABLE_TOPIC_INTEREST or self.is_quiet_hours():
            return False, ""

        if not self._topic_probe_ok(text):
            return False, ""
        # 进程刚启动时不知道这个群冷场了多久，宁可不接话，避免重启后乱接一句话
        if prev_activity_ts <= 0:
            return False, ""

        gap = now - prev_activity_ts
        if gap < tuning.get_int("TOPIC_GAP_SEC", settings.TOPIC_GAP_SEC):
            return False, ""

        gap_desc = f"约 {int(gap // 3600)} 小时" if gap >= 3600 else f"约 {int(gap // 60)} 分钟"
        return True, gap_desc

    def _interest_judge(
        self,
        group_id: str,
        sender: str,
        text: str,
        gap_desc: str,
        multi_speaker: bool = False,
    ) -> str:
        """
        L2.5 正式判定：调轻量判定器，通过就返回「她感兴趣的那个点」，否则返回空串。

        text 可能是这一波连续发言的合并探针：同一人连发时按行拼接，
        多人接话时每行带 `[说话人]:` 前缀（multi_speaker=True），
        这样判定器不会把几个人的话误读成一个人说的。
        """
        body = (text or "").strip()
        if not body:
            return ""

        # 上下文取最近几条，剔除已经并入探针的那部分（避免同一句出现两次）。
        # 多人探针带 `[昵称]: ` 前缀，历史里存的是原文，所以要剥掉前缀再比对。
        recent = pet_engine.get_recent_history(group_id, limit=8)
        merged_lines: set[str] = set()
        for ln in body.splitlines():
            s = ln.strip()
            if not s:
                continue
            merged_lines.add(re.sub(r"^\[[^\]]{1,40}\]:\s*", "", s))
        # 已并入探针的句子要从上下文里整体移除，否则同一句会同时出现在「探针」和「更早的几句」里
        if merged_lines:
            recent = [m for m in recent if (m.get("content") or "").strip() not in merged_lines]

        angle = brain.judge_topic_interest(
            sender=sender,
            text=body,
            recent_history=recent,
            gap_desc=gap_desc,
            at_others="@" in body,
            multi_speaker=multi_speaker,
        )
        metrics.record("l2_5", group_id, bool(angle))
        if not angle:
            return ""

        logger.info(
            "🔥 L2.5 兴趣放行：%s 隔 %s 开话题「%s」，她想说=%s",
            sender,
            gap_desc,
            body[:40].replace("\n", " / "),
            angle,
        )
        return angle

    # ------------------------------------------------------------------
    # L2 / L2.5 去抖：群里连发时先挂起，等「发言停顿」再判定
    # ------------------------------------------------------------------

    def _append_burst_locked(self, item: dict, sender: str, text: str) -> None:
        """
        把一条发言并进这一波的合并探针（调用方必须已持有 _pending_lock）。

        会挡掉指令、原始 XML、纯符号这几类 —— 它们并进去只会污染判定，
        但「群还在说话」这件事由 _touch_pending 单独续期，不受影响。

        攒满 TRIGGER_BURST_MAX_ITEMS（默认 5，与 L2 的上下文窗口一致）就把 due
        拉到当前时刻：这一波已经够长了，不必再等停顿，整批一次性交给判定器。
        """
        body = (text or "").strip()
        if not body or not self._burst_item_ok(body):
            return
        burst = item.setdefault("burst", [])
        cap = max(1, tuning.get_int("TRIGGER_BURST_MAX_ITEMS", settings.TRIGGER_BURST_MAX_ITEMS))
        if len(burst) >= cap:
            item["flushed"] = True
            item["due"] = 0.0
            return
        who = (sender or "").strip()
        if burst and burst[-1].get("text") == body and (burst[-1].get("sender") or "") == who:
            return
        burst.append({"sender": who, "text": body})
        if len(burst) >= cap:
            # 已经攒满判定窗口：立刻送判，不再等停顿
            item["flushed"] = True
            item["due"] = 0.0

    def _defer_trigger(
        self,
        group_id: str,
        kind: str,
        sender: str,
        text: str,
        quoted_sender: str,
        gap_desc: str,
        now: float,
        gap_sec: float = 0.0,
    ) -> None:
        """把一次待判定登记进队列，due 时间由「最后一条消息」决定（新的覆盖旧的）。"""
        body = (text or "").strip()
        with self._pending_lock:
            existing = self._pending_trigger.get(group_id)
            if existing is not None:
                if existing.get("flushed"):
                    # 这一波已经攒满、正在等发车，新来的没赶上，交给下一轮
                    return
                # 同一波里既像「接我话」又像「冷场开话题」时，接我话优先级更高（信号更明确）
                if kind == "l2" and existing.get("kind") != "l2":
                    existing["kind"] = "l2"
                # 同一波对话里的后续发言：保留已有 burst，只续期
                existing["due"] = now + tuning.get_float("TRIGGER_DEBOUNCE_SEC", settings.TRIGGER_DEBOUNCE_SEC)
                if quoted_sender:
                    existing["quoted"] = quoted_sender
                self._append_burst_locked(existing, sender, body)
                return
            self._pending_trigger[group_id] = {
                "group_id": group_id,
                "kind": kind,  # "l2" | "interest"
                "sender": sender,
                # 每项记说话人：多人接话时探针要带 [昵称] 前缀，不能让判定器以为是一人连发
                "burst": [{"sender": (sender or "").strip(), "text": body}],
                "quoted": quoted_sender,
                "gap_desc": gap_desc,
                # 记下这一波开口时的冷场间隔：L2 判 NO 后要靠它决定能不能兜底走 L2.5
                "gap_sec": float(gap_sec or 0.0),
                "due": now + tuning.get_float("TRIGGER_DEBOUNCE_SEC", settings.TRIGGER_DEBOUNCE_SEC),
                "start": now,
            }
        logger.debug("⏳ 去抖挂起 [%s/%s] due=+%.1fs: %s", group_id, kind, tuning.get_float("TRIGGER_DEBOUNCE_SEC", settings.TRIGGER_DEBOUNCE_SEC), body[:30])

    def _touch_pending(self, group_id: str, now: float, text: str = "", sender: str = "") -> None:
        """
        群里每来一条消息就把停顿时钟往后推：只要还在连着说话，就不判定。

        同时把这条也并进 burst —— 连发时包袱经常在最后一句（「…」「现在又好了草」），
        只拿第一条去判定会漏掉关键信息。条数上限见 TRIGGER_BURST_MAX_ITEMS。
        """
        body = (text or "").strip()
        with self._pending_lock:
            item = self._pending_trigger.get(group_id)
            if item is None or item.get("flushed"):
                return
            item["due"] = now + tuning.get_float("TRIGGER_DEBOUNCE_SEC", settings.TRIGGER_DEBOUNCE_SEC)
            self._append_burst_locked(item, sender, body)

    def _cancel_pending(self, group_id: str) -> None:
        """已经用别的方式回复了（@唤醒、指令、图片），作废本群挂起的判定，避免二次回复。"""
        with self._pending_lock:
            self._pending_trigger.pop(group_id, None)

    # ------------------------------------------------------------------
    # 开口前短去抖：已决定要回，先等这一口气说完
    # ------------------------------------------------------------------

    def _defer_reply(
        self,
        *,
        group_id: str,
        sender: str,
        text: str,
        now: float,
        interest_angle: str = "",
        image_path: Path | None = None,
        image_only: bool = False,
        vision_note: str = "",
        defer_voice: bool = False,
        allow_voice: bool = True,
        voice_request: bool = False,
    ) -> None:
        """把「已经决定要回的这一轮」挂起 REPLY_SETTLE_SEC 秒再生成。

        2026-12-03 18:42 现场：xxkk🥕 先 @「这个电脑多少钱 怎么样」，图 12 秒后才到，
        她按「没图」答了一轮；图到了又按「纯图」答了一轮；接着「去网上搜一下」派活，
        工具那边既没图也没上下文。三轮里每一轮都只看到半截信息，全部答偏。
        判定层（要不要回）本来就有 TRIGGER_DEBOUNCE_SEC，缺的是「要回了，也再等一下」：
        这口气里跟着来的文字并进同一句，跟着来的图直接挂到这一轮，一起看、一起答。
        """
        settle = max(0.0, settings.REPLY_SETTLE_SEC)
        cutoff = max(settle, settings.REPLY_SETTLE_MAX_WAIT_SEC)
        body = (text or "").strip()
        with self._pending_lock:
            item = self._pending_replies.get(group_id)
            if item is None:
                self._pending_replies[group_id] = {
                    "group_id": group_id,
                    "sender": sender,
                    "lines": [{"sender": sender, "text": body}] if body else [],
                    "interest_angle": interest_angle,
                    "image_path": image_path,
                    "image_only": bool(image_only),
                    "vision_note": vision_note,
                    "defer_voice": defer_voice,
                    "allow_voice": allow_voice,
                    "voice_request": bool(voice_request),
                    "start": now,
                    "due": now + settle,
                    "cutoff": now + cutoff,
                }
                logger.debug("⏳ 开口前去抖 [%s] +%.1fs: %s", group_id, settle, body[:30])
                return
            self._merge_into_pending_locked(item, sender, body, image_path, vision_note, now, settle, cutoff)

    @staticmethod
    def _merge_into_pending_locked(
        item: dict,
        sender: str,
        text: str,
        image_path: Path | None,
        vision_note: str,
        now: float,
        settle: float,
        cutoff: float,
    ) -> None:
        body = (text or "").strip()
        if body and body not in [x["text"] for x in item["lines"]]:
            item["lines"].append({"sender": sender, "text": body})
        if image_path is not None:
            # 图直接挂到这一轮：等会儿生成时图文一起看，不再单独走「纯图要不要接」那条路
            item["image_path"] = image_path
            item["image_only"] = False
            if vision_note:
                item["vision_note"] = vision_note
        item["due"] = min(now + settle, float(item["cutoff"]))

    def _merge_into_pending_reply(
        self,
        group_id: str,
        sender: str,
        text: str,
        image_path: Path | None,
        now: float,
        vision_note: str = "",
    ) -> bool:
        """这一轮还在等，把新到的消息并进去。返回 True = 已被吞掉，本轮不必再处理。"""
        body = (text or "").strip()
        if body.startswith("/"):
            # 指令不并进闲聊：让它自己走，挂起的那轮立刻发车
            with self._pending_lock:
                item = self._pending_replies.get(group_id)
                if item is not None:
                    item["due"] = 0.0
            return False
        with self._pending_lock:
            item = self._pending_replies.get(group_id)
            if item is None:
                return False
            self._merge_into_pending_locked(
                item, sender, body, image_path, vision_note, now,
                max(0.0, settings.REPLY_SETTLE_SEC), float(item["cutoff"]),
            )
            merged = len(item["lines"])
        logger.info(
            "[%s] ⏳ 还在等开口，把 %s 的新消息并入这一轮（共 %d 段%s）",
            group_id, sender, merged, "，含图片" if image_path is not None else "",
        )
        return True

    def _flush_pending_replies(self, now: float) -> list[tuple[str, BotResponse]]:
        """到点的挂起回复在这里真正生成（由适配器每秒调用 pop_due_triggers 触发）。"""
        with self._pending_lock:
            due = [
                gid
                for gid, item in self._pending_replies.items()
                if now >= float(item.get("due") or 0.0) or now >= float(item.get("cutoff") or 0.0)
            ]
            items = [(gid, self._pending_replies.pop(gid)) for gid in due]

        results: list[tuple[str, BotResponse]] = []
        for gid, item in items:
            lines = [x for x in item.get("lines") or [] if (x.get("text") or "").strip()]
            senders = {x["sender"] for x in lines}
            if len(senders) > 1:
                text = "\n".join(f"[{x['sender']}]: {x['text']}" for x in lines)
            else:
                text = "\n".join(x["text"] for x in lines)
            image_path = item.get("image_path")
            if not text and image_path is None:
                continue
            try:
                resp = self._compose_reply(
                    group_id=gid,
                    sender=item.get("sender") or "",
                    text=text,
                    quoted_sender="",
                    now=now,
                    interest_angle=item.get("interest_angle") or "",
                    image_path=image_path,
                    image_only=bool(item.get("image_only")) and image_path is not None,
                    vision_note=item.get("vision_note") or "",
                )
            except Exception:
                logger.exception("[%s] 去抖后的回复生成失败", gid)
                continue
            if (
                item.get("allow_voice", True)
                and item.get("voice_request")
                and resp.should_reply
                and resp.text
            ):
                resp.add_voice(deferred=bool(item.get("defer_voice")))
            try:
                import humanize

                resp.lead_delay_hint = humanize.typing_delay(
                    resp.text or "", elapsed=max(0.0, now - float(item.get("start") or now))
                )
            except Exception:  # noqa: BLE001 - 算不出来就不装这个停顿
                resp.lead_delay_hint = 0.0
            results.append((gid, resp))
        return results


    @staticmethod
    def _compose_burst(burst: list[dict], primary: str = "last") -> tuple[str, str, bool]:
        """
        把一波发言拼成判定探针，返回 (探针文本, 主说话人, 是否多人)。

        - 同一人连发：按行拼接，保持「一个人一口气说完」的语义；
        - 多人接话：每行加 `[昵称]:` 前缀，判定器才能分清谁说了什么（否则会张冠李戴）；
        - 主说话人：L2 取最后一条（要判的是「现在这句」），L2.5 取第一条（冷场开话题的人）。
        """
        items = [b for b in (burst or []) if (b.get("text") or "").strip()]
        if not items:
            return "", "", False
        senders: list[str] = []
        for b in items:
            who = (b.get("sender") or "").strip()
            if who and who not in senders:
                senders.append(who)
        multi = len(senders) > 1
        if multi:
            probe = "\n".join(f"[{(b.get('sender') or '群友').strip()}]: {b['text'].strip()}" for b in items)
        else:
            probe = "\n".join(b["text"].strip() for b in items)
        target = items[0] if primary == "first" else items[-1]
        return probe, (target.get("sender") or "").strip(), multi

    def _judge_pending(self, item: dict) -> tuple[bool, str, str, str]:
        """
        执行一次挂起的判定，返回 (是否要回复, 她感兴趣的点, 探针文本, 主说话人)。

        - L2.5：判定对象是这一波的**全部**发言（合并探针），因为要看整段话题落在她兴趣区哪一块；
        - L2：判定对象只取**最后一句**（「现在这句是不是在接我话」），
              前面的几句已经落库成历史上下文，再拼进探针只会重复。
        """
        group_id = item["group_id"]
        fallback = (item.get("sender") or "").strip()
        if item.get("kind") == "interest":
            probe, who, multi = self._compose_burst(item.get("burst") or [], primary="first")
            angle = self._interest_judge(
                group_id,
                who or fallback,
                probe,
                item.get("gap_desc", ""),
                multi_speaker=multi,
            )
            return bool(angle), angle, probe, who or fallback

        burst = [b for b in (item.get("burst") or []) if (b.get("text") or "").strip()]
        last = burst[-1] if burst else {"sender": fallback, "text": ""}
        text = (last.get("text") or "").strip()
        who = (last.get("sender") or "").strip() or fallback
        if self._followup_judge(group_id, who, text):
            return True, "", text, who

        # L2 判 NO：如果这一波原本就是「冷场后重开的话题」，交还 L2.5 兜底。
        # 只在冷场间隔真的达标、且不在静默期时才多花这一次判定。
        gap = float(item.get("gap_sec") or 0.0)
        if (
            gap >= tuning.get_int("TOPIC_GAP_SEC", settings.TOPIC_GAP_SEC)
            and settings.ENABLE_TOPIC_INTEREST
            and not self.is_quiet_hours()
        ):
            probe2, who2, multi2 = self._compose_burst(burst, primary="first")
            if self._topic_probe_ok(probe2):
                gap_desc = (
                    f"约 {int(gap // 3600)} 小时" if gap >= 3600 else f"约 {int(gap // 60)} 分钟"
                )
                angle = self._interest_judge(
                    group_id,
                    who2 or fallback,
                    probe2,
                    gap_desc,
                    multi_speaker=multi2,
                )
                if angle:
                    return True, angle, probe2, who2 or fallback
        return False, "", text, who

    def pop_due_triggers(self, now: float | None = None) -> list[tuple[str, BotResponse]]:
        """
        把「停顿够久」的挂起判定执行掉，返回待发送的 (group_id, 回复)。

        由适配器每秒轮询调用（微信通道在 wxauto_adapter 的巡检循环里）。
        返回空列表表示没有需要发送的内容。
        """
        now = time.time() if now is None else now
        max_wait = settings.TRIGGER_DEBOUNCE_MAX_WAIT_SEC

        def _is_due(item: dict) -> bool:
            due = item.get("due", 0.0)
            start = item.get("start", due)
            # 正常情况下等停顿；但群里一直不停顿时，最多等 max_wait 就强制判定，避免永远排不上
            return now >= due or (max_wait > 0 and (now - start) >= max_wait)

        with self._pending_lock:
            due_images = [key for key, item in self._pending_image_questions.items() if now >= item.due]
            images = [(key, self._pending_image_questions.pop(key)) for key in due_images]
            for gid, _ in due_images:
                self._pending_trigger.pop(gid, None)
            due_groups = [gid for gid, item in self._pending_trigger.items() if _is_due(item)]
            items = [(gid, self._pending_trigger.pop(gid)) for gid in due_groups]

        results: list[tuple[str, BotResponse]] = []
        for (gid, sender), question in images:
            try:
                results.append((gid, self._reply_to_image_question(gid, sender, question, now)))
            except Exception:
                logger.exception("[%s] 等图超时后的回复生成失败", gid)
        for gid, item in items:
            try:
                should_reply, angle, probe, who = self._judge_pending(item)
            except Exception as exc:
                logger.warning("去抖判定异常 [%s]: %s", gid, exc)
                continue
            if not should_reply:
                continue
            logger.info(
                "⏱ 停顿后判定通过 [%s/%s]: %s",
                gid,
                item.get("kind"),
                probe[:40].replace("\n", " / "),
            )
            # 合并探针里的原始单条，回复前从历史尾部摘掉，避免模型以为群友说了两遍
            if item.get("kind") == "interest":
                strip_texts = [
                    b["text"].strip() for b in (item.get("burst") or []) if (b.get("text") or "").strip()
                ]
            else:
                strip_texts = [probe] if probe else []
            try:
                resp = self._compose_reply(
                    group_id=gid,
                    sender=who,
                    text=probe,
                    quoted_sender=item.get("quoted", ""),
                    now=now,
                    interest_angle=angle,
                    allow_image_lookup=(item.get("kind") != "interest"),
                    history_strip=strip_texts,
                )
            except Exception as exc:
                logger.warning("去抖回复生成异常 [%s]: %s", gid, exc)
                continue
            results.append((gid, resp))
        # 开口前短去抖里到点的那几轮，在这里一起生成发出去
        results.extend(self._flush_pending_replies(now))
        return results

    def _handle_command(
        self, group_id: str, sender: str, text: str, *, defer_voice: bool = False, allow_voice: bool = True
    ) -> BotResponse | None:
        cmd = text.strip()
        voice_command = voice_tts.VOICE_COMMAND.match(cmd)
        if voice_command:
            spoken_text = cmd[voice_command.end():].strip()
            if not spoken_text:
                return BotResponse(should_reply=True, text="用法：/语音 要念的内容")
            response = BotResponse(should_reply=True, text=spoken_text, voice_only=True)
            if allow_voice:
                response.add_voice(deferred=defer_voice)
            return response

        if cmd in ("/状态", "查鱼", "/鱼状态"):
            st = pet_engine.get_status()
            aff = pet_engine.get_user_affinity(group_id, sender)
            next_info = f" / {st.next_exp}" if st.next_exp else " (满级!)"
            reply_text = (
                f"🐋 【{settings.BOT_NAME}养殖报告】\n"
                f"等级：{st.title}（EXP {st.exp}{next_info}）\n"
                f"饱食度：{progress_bar(st.hunger)} {st.hunger}/100\n"
                f"心情值：{progress_bar(st.mood)} {st.mood}/100\n"
                f"累计吃白饭：{st.total_tokens} Tokens｜锐评图片：{st.total_images} 张\n"
                f"你（{sender}）的关系：{aff['title']}（好感度 {aff['affinity']}/100）"
            )
            # 命令回复是模板话术，不是她自己写的，没有 [图:xxx] 就不配图
            sticker = None
            return BotResponse(
                should_reply=True,
                text=reply_text,
                sticker_path=sticker,
                sticker_url=sticker_manager.to_web_url(sticker),
                mood=st.mood_tag,
                status=st,
            )

        if cmd in ("/投喂", "喂白饭", "/喂白饭", "投喂"):
            st = pet_engine.record_interaction(
                group_id=group_id,
                user_name=sender,
                hunger_delta=22,
                mood_delta=10,
                exp_delta=15,
                affinity_delta=6,
                is_feed=True,
            )
            aff = pet_engine.get_user_affinity(group_id, sender)
            reply_text = (
                f"🍚 谢了 {sender} 这碗白饭\n"
                f"饱食度 → {st.hunger}/100｜心情 → {st.mood}/100｜"
                f"对 {sender} 的好感度涨到 {aff['affinity']}（{aff['title']}）"
            )
            # 命令回复是模板话术，不是她自己写的，没有 [图:xxx] 就不配图
            sticker = None
            return BotResponse(
                should_reply=True,
                text=reply_text,
                sticker_path=sticker,
                sticker_url=sticker_manager.to_web_url(sticker),
                mood="happy",
                status=st,
            )

        if cmd in ("/摸鱼", "摸摸鱼", "/撸鱼"):
            lucky = random.random() < 0.7
            if lucky:
                st = pet_engine.record_interaction(
                    group_id=group_id,
                    user_name=sender,
                    hunger_delta=-2,
                    mood_delta=12,
                    exp_delta=6,
                    affinity_delta=4,
                )
                reply_text = f"呼噜呼噜～算 {sender} 会摸，本大肥鱼今天心情不错就陪你一起躺平摸鱼吧！心情 → {st.mood}/100"
                mood = "sleepy"
            else:
                st = pet_engine.record_interaction(
                    group_id=group_id,
                    user_name=sender,
                    hunger_delta=-3,
                    mood_delta=-2,
                    exp_delta=4,
                    affinity_delta=1,
                )
                reply_text = f"杂鱼 {sender} 别光动手动脚不给饭吃！快发 `/投喂` 进贡白饭！"
                mood = "hungry"
            # 命令回复是模板话术，不是她自己写的，没有 [图:xxx] 就不配图
            sticker = None
            return BotResponse(
                should_reply=True,
                text=reply_text,
                sticker_path=sticker,
                sticker_url=sticker_manager.to_web_url(sticker),
                mood=mood,
                status=st,
            )

        if cmd in ("/鱼塘榜", "鱼塘榜", "/排行榜"):
            board = pet_engine.get_leaderboard(group_id=group_id, limit=5)
            st = pet_engine.get_status()
            if not board:
                reply_text = "🐟 鱼塘里还空荡荡的，快发 `/投喂` 成为第一任白饭金主吧！"
            else:
                lines = ["🏆 【本群大肥鱼饲主榜】"]
                medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]
                for idx, item in enumerate(board):
                    lines.append(
                        f"{medals[idx]} {item['user_name']} — 好感 {item['affinity']}（{item['title']}｜投喂 {item['feed_count']} 次）"
                    )
                reply_text = "\n".join(lines)
            # 命令回复是模板话术，不是她自己写的，没有 [图:xxx] 就不配图
            sticker = None
            return BotResponse(
                should_reply=True,
                text=reply_text,
                sticker_path=sticker,
                sticker_url=sticker_manager.to_web_url(sticker),
                mood="happy",
                status=st,
            )

        if cmd in ("/帮助", "帮助", "/help"):
            st = pet_engine.get_status()
            reply_text = (
                f"🐋 【{settings.BOT_NAME}使用指南】\n"
                f"• 群里 `@{settings.BOT_NAME}` 或引用回复即唤醒，发图支持高清识图吐槽\n"
                f"• `/简报` / `/资讯 [游戏|科技|AI]`：拉取最新游戏/科技/AI 省流简报（每天 19:30 自动发）\n"
                f"• `/喜加一` / `/史低`：查本周 Epic 免费与 Steam 热门史低（每周四晚自动发）\n"
                f"• `/总结 [条数]` / `/爬楼`：把刚才错过的群聊压成省流摘要\n"
                f"• `/立flag 内容` / `/flag` / `/完结flag 编号` / `/翻车flag 编号`：群友 Flag 公开账本\n"
                f"• `/投喂` / `/摸鱼` / `/状态` / `/鱼塘榜`：养鱼互动\n"
                f"• `/语音 内容`（或 `/念 内容`）：朗读文字\n"
                f"• `/记住 内容` / `/记忆` / `/日记` / `/写日记`：四层记忆与日记\n"
                f"• `/统计`：查看 L2/L2.5 子代理调用统计\n"
                f"• `/定时` / `/取消定时 ID`：定时提醒或 AI 定时任务\n"
                f"• `/搜图 关键词`（或图片直链）：联网搜图并直接发群里\n"
                f"• `/dsh 任务` / `/dsh 续 指令` / `/dsh状态`：派发独立后台重任务（仅主人）\n"
                f"• `/确认 码` / `/取消 码` / `/待确认`：高危操作二次确认\n"
                f"• `/更新` / `/重启`：拉取最新代码并重启（仅主人）"
            )
            return BotResponse(should_reply=True, text=reply_text, mood="happy", status=st)

        brief_match = re.match(r"^/(?:简报|早报|资讯|新闻)(?:\s*(.*))?$", cmd)
        if brief_match:
            st = pet_engine.get_status()
            cat = (brief_match.group(1) or "all").strip()
            reply_text = practical_brief.build_daily_brief(brain, category=cat, manual=True)
            return BotResponse(should_reply=True, text=reply_text, bubbles=[reply_text], mood="smug", status=st)

        if cmd in ("/喜加一", "/白嫖", "/史低", "喜加一"):
            st = pet_engine.get_status()
            reply_text = practical_brief.build_freebies_brief(brain, manual=True)
            return BotResponse(should_reply=True, text=reply_text, bubbles=[reply_text], mood="happy", status=st)

        sum_match = re.match(r"^/(?:总结|爬楼|省流)(?:\s+(\d+))?$", cmd)
        if sum_match:
            st = pet_engine.get_status()
            limit_n = int(sum_match.group(1)) if sum_match.group(1) else 120
            reply_text = practical_brief.summarize_group_chat(brain, group_id, limit=limit_n)
            return BotResponse(should_reply=True, text=reply_text, bubbles=[reply_text], mood="smug", status=st)

        if cmd.startswith("/立flag") or cmd.startswith("/立Flag") or cmd.startswith("/立FLAG"):
            st = pet_engine.get_status()
            body = cmd[6:].strip()
            ok_f, msg_f = practical_brief.add_flag(group_id, sender, body)
            return BotResponse(should_reply=True, text=msg_f, mood="smug" if ok_f else "angry", status=st)

        if cmd.lower() in ("/flag", "/查flag", "/flag榜", "查flag"):
            st = pet_engine.get_status()
            reply_text = practical_brief.list_flags(group_id)
            return BotResponse(should_reply=True, text=reply_text, bubbles=[reply_text], mood="smug", status=st)

        resolve_flag_match = re.match(r"^/(完结|完成|翻车)(?:flag|Flag|FLAG)\s+([A-Za-z0-9#]+)$", cmd)
        if resolve_flag_match:
            st = pet_engine.get_status()
            verb, fid = resolve_flag_match.group(1), resolve_flag_match.group(2)
            outcome = "failed" if verb == "翻车" else "done"
            ok_r, msg_r = practical_brief.resolve_flag(group_id, fid, outcome=outcome)
            return BotResponse(should_reply=True, text=msg_r, mood="happy" if ok_r else "smug", status=st)

        if cmd.startswith("/记住"):
            fact = cmd[3:].strip()
            st = pet_engine.get_status()
            if not fact:
                return BotResponse(should_reply=True, text="格式：/记住 要记住的事（比如：/记住 贝贝玩亚索老0-8）", mood="smug", status=st)
            ok, msg = memory_store.remember(
                text=fact,
                level="important",
                tags=[sender, "群友嘱咐"],
                source="owner",
                group_id=group_id,
                raw=cmd,
            )
            reply_text = f"记进小本本里了！{msg}" if ok else f"记不了：{msg}"
            return BotResponse(should_reply=True, text=reply_text, mood="love" if ok else "angry", status=st)

        if cmd in ("/记忆", "查记忆"):
            st = pet_engine.get_status()
            ms = memory_store.stats(group_id=group_id)
            lv = ms["levels"]
            reply_text = (
                f"🧠 【大肥鱼四层记忆状态】\n"
                f"L1 识海节点：{ms['total_nodes']} 条（core {lv['core']} / important {lv['important']} / normal {lv['normal']}）\n"
                f"标签联想边：{ms['total_edges']} 条｜今日主动记忆：{ms['today_self_writes']}/{ms['daily_limit']}\n"
                f"L2 日记：{ms['group_diaries']} 篇（含早期无群标记的）"
            )
            return BotResponse(should_reply=True, text=reply_text, mood="happy", status=st)

        if cmd in ("/日记", "看日记"):
            st = pet_engine.get_status()
            diaries = memory_store.read_recent_diaries(limit=3, group_id=group_id)
            if not diaries:
                reply_text = f"📔 还没写过日记呢，每晚 0:45 的夜间复盘会写一篇今天的群聊日记！"
            else:
                lines = ["📔 【大肥鱼最近日记】"]
                for d in diaries:
                    lines.append(f"• {d.get('时间', '')} [{d.get('心情', '')}] {d.get('内容', '')}")
                reply_text = "\n".join(lines)
            return BotResponse(should_reply=True, text=reply_text, mood="happy", status=st)

        if cmd in ("/写日记", "写日记"):
            st = pet_engine.get_status()
            # 手动写日记也给「今天一整天」的素材，而不是睡前那 40 条
            today = datetime.now().strftime("%Y-%m-%d")
            recent = self._collect_day_material(group_id, today) or pet_engine.get_recent_history(
                group_id, limit=40
            )
            if not recent:
                return BotResponse(should_reply=True, text=f"📔 这个群还没来得及聊啥，没素材写日记", mood="sleepy", status=st)
            ok = brain.write_daily_diary(recent, st, group_id=group_id, day=today)
            if ok:
                latest = memory_store.read_recent_diaries(limit=1, group_id=group_id)
                d = latest[0] if latest else {}
                reply_text = f"📔 写完啦 [{d.get('心情', '')}] {d.get('内容', '')}"
            else:
                reply_text = "📔 日记没写成：今天已经写过差不多的了，或者模型返回了空内容（日志里有具体原因）"
            return BotResponse(should_reply=True, text=reply_text, mood="happy" if ok else "sleepy", status=st)

        if cmd in ("/统计", "/日报", "看统计") or cmd.startswith("/统计 "):
            st = pet_engine.get_status()
            arg = cmd.split(maxsplit=1)[1].strip() if " " in cmd else ""
            if arg in ("昨天", "昨日"):
                day = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            elif arg:
                try:
                    day = datetime.strptime(arg, "%Y-%m-%d").strftime("%Y-%m-%d")
                except ValueError:
                    return BotResponse(
                        should_reply=True,
                        text="格式：/统计（今天）、/统计 昨天、/统计 2026-11-24",
                        mood="smug",
                        status=st,
                    )
            else:
                day = datetime.now().strftime("%Y-%m-%d")
            return BotResponse(should_reply=True, text=metrics.build_report(day), mood="smug", status=st)

        if cmd.startswith("/学黑话"):
            body = cmd[4:].strip()
            st = pet_engine.get_status()
            parts = body.split(maxsplit=1)
            if len(parts) < 2:
                return BotResponse(should_reply=True, text="格式：/学黑话 词 意思（比如：/学黑话 致竞 群友常去的老地方桌游店）", mood="smug", status=st)
            ok, msg = slang_book.learn(group_id, parts[0], parts[1])
            return BotResponse(should_reply=True, text=f"懂了！{msg}" if ok else msg, mood="happy", status=st)

        if cmd in ("/黑话", "查黑话"):
            st = pet_engine.get_status()
            terms = slang_book.list_terms(group_id)
            if not terms:
                return BotResponse(should_reply=True, text=f"📖 还没学过本群黑话呢，发 `/学黑话 词 意思` 教我！", mood="happy", status=st)
            lines = ["📖 【本群黑话小本本】"] + [f"• {k}：{v}" for k, v in list(terms.items())[:12]]
            return BotResponse(should_reply=True, text="\n".join(lines), mood="smug", status=st)

        if cmd in ("/人设", "查人设", "/进化"):
            st = pet_engine.get_status()
            active = get_active_persona()
            evos = get_evolutions(active)
            lines = [f"✨ 【当前人设：{active}｜自我进化记录】"] + [f"• {e}" for e in evos]
            return BotResponse(should_reply=True, text="\n".join(lines), mood="happy", status=st)

        if cmd in ("/当前人设", "/人设列表", "人设列表"):
            st = pet_engine.get_status()
            lines = ["🎭 【可用人设列表】"]
            for p in list_personas():
                mark = "✅ 当前" if p["active"] else "  可选"
                lines.append(f"• {mark}：{p['label']} (`{p['key']}`)")
            lines.append("现在只有大肥鱼一个人设，不用切换")
            return BotResponse(should_reply=True, text="\n".join(lines), mood="happy", status=st)

        switch_match = re.match(r"^/(?:切换人设|换人设)(?:\s*(.*))?$", cmd)
        if switch_match:
            st = pet_engine.get_status()
            target_p = (switch_match.group(1) or "").strip()
            if not target_p:
                return BotResponse(
                    should_reply=True,
                    text="现在只有大肥鱼一个人设，不用切换",
                    mood="smug",
                    status=st,
                )
            ok_sw, msg_sw = set_active_persona(target_p)
            return BotResponse(
                should_reply=True,
                text=f"🎭 {msg_sw}" if ok_sw else f"❌ {msg_sw}",
                mood="happy" if ok_sw else "smug",
                status=st,
            )

        if cmd in ("/定时", "查定时", "/定时任务"):
            st = pet_engine.get_status()
            tasks = scheduler.list_tasks(group_id=group_id)
            if not tasks:
                return BotResponse(
                    should_reply=True,
                    text=f"⏰ 当前群里还没有定时任务！直接对我说「10分钟后提醒我xxx」或「每天8点30查一下天气」就行",
                    mood="happy",
                    status=st,
                )
            lines = ["⏰ 【本群定时任务列表】"]
            for t in tasks:
                m_tag = "AI执行" if t.get("mode") == "ai_task" else "提醒"
                lines.append(f"• #{t['id']}｜{t['desc']}｜[{m_tag}] {t['content']}")
            return BotResponse(should_reply=True, text="\n".join(lines), mood="happy", status=st)

        if cmd.startswith("/取消定时"):
            tid = cmd[5:].strip()
            st = pet_engine.get_status()
            if not tid:
                return BotResponse(should_reply=True, text="格式：/取消定时 任务ID（先发 /定时 看ID）", mood="smug", status=st)
            _, msg = scheduler.delete_task(tid)
            return BotResponse(should_reply=True, text=f"{msg}", mood="happy", status=st)

        if cmd in ("/更新", "/拉代码", "/gitpull"):
            st = pet_engine.get_status()
            if not is_owner(sender):
                return BotResponse(should_reply=True, text="🛑 只有主人才可以让我拉取代码更新哦~", mood="angry", status=st)
            ok, detail = git_pull_and_check()
            if ok:
                restart_msg = request_restart(reason="主人指令更新代码", notify_group=group_id)
                return BotResponse(should_reply=True, text=f"🔄 {detail}\n♻️ {restart_msg}", mood="happy", status=st)
            return BotResponse(should_reply=True, text=f"📦 {detail}", mood="smug", status=st)

        if cmd in ("/重启", "/restart"):
            st = pet_engine.get_status()
            if not is_owner(sender):
                return BotResponse(should_reply=True, text="🛑 只有主人才可以重启大肥鱼哦~", mood="angry", status=st)
            restart_msg = request_restart(reason="主人发送 /重启 指令", notify_group=group_id)
            return BotResponse(should_reply=True, text=f"♻️ 收到！{restart_msg}", mood="happy", status=st)

        if cmd in ("/dsh状态", "/后台任务", "/dsh任务"):
            st = pet_engine.get_status()
            if not is_owner(sender):
                return BotResponse(should_reply=True, text="🛑 只有主人才可以查看后台 DSH 任务哦~", mood="angry", status=st)
            ok_dsh, dsh_info = is_dsh_available()
            jobs = list_dsh_jobs(group_id=group_id, limit=5)
            lines = [f"🤖 【DSH 后台引擎】{'已就绪' if ok_dsh else '未就绪'}（{dsh_info}）"]
            if not jobs:
                lines.append("• 当前群暂无后台 DSH 任务记录")
            else:
                for j in jobs:
                    preview = j["task"][:36] + ("..." if len(j["task"]) > 36 else "")
                    lines.append(f"• #{j['job_id']} [{j['status']}｜{j['duration_sec']}s] {preview}")
            return BotResponse(should_reply=True, text="\n".join(lines), mood="happy", status=st)

        if cmd == "/dsh" or cmd.startswith("/dsh ") or cmd.startswith("/dsh\n"):
            st = pet_engine.get_status()
            if not is_owner(sender):
                return BotResponse(should_reply=True, text="🛑 只有主人才可以派发后台 DSH 任务哦~", mood="angry", status=st)
            body = cmd[4:].strip()
            if not body:
                return BotResponse(
                    should_reply=True,
                    text="格式：`/dsh 帮我写个xxx项目` 或 `/dsh 续 再加个暗黑模式`",
                    mood="smug",
                    status=st,
                )
            sid = ""
            task_text = body
            if body == "续" or body.startswith("续 ") or body.startswith("续\n"):
                sid = "last"
                task_text = body[1:].strip()
                if not task_text:
                    return BotResponse(should_reply=True, text=f"请在 `/dsh 续 ` 后面写明要追加的任务要求~", mood="smug", status=st)
            dsh_params = {"task": task_text, "session_id": sid}
            is_danger, reasons = assess_danger("delegate_to_dsh", dsh_params, user_text=task_text)
            if is_danger:
                _, confirm_card = stage_pending_action(
                    group_id=group_id,
                    sender=sender,
                    action_type="delegate_to_dsh",
                    params=dsh_params,
                    reasons=reasons,
                    preview=task_text,
                )
                return BotResponse(should_reply=True, text=confirm_card, mood="shocked", status=st)
            ok, payload = submit_dsh_job(group_id=group_id, sender=sender, task=task_text, session_id=sid)
            if ok and isinstance(payload, dict):
                sid_label = payload.get("session_id") or "新建会话（DSH 自动分配）"
                reply_text = (
                    f"🚀 已交给独立 DSH 后台开工（不卡群聊，重启也不中断）！\n"
                    f"• 任务号：`{payload['job_id']}`\n"
                    f"• 会话ID：`{sid_label}`\n"
                    f"做完会自动发回群里，中途发 `/dsh状态` 可看进度。"
                )
                return BotResponse(should_reply=True, text=reply_text, mood="happy", status=st)
            return BotResponse(should_reply=True, text=f"❌ 派单失败：{payload}", mood="angry", status=st)

        search_img_match = re.match(r"^/(?:搜图|找图|发图)(?:\s*(.*))?$", cmd)
        if search_img_match:
            st = pet_engine.get_status()
            target_q = (search_img_match.group(1) or "").strip()
            if not target_q:
                return BotResponse(
                    should_reply=True,
                    text="格式：`/搜图 关键词` 或 `/搜图 图片直链`（比如：`/搜图 原神 刻晴`）",
                    mood="smug",
                    status=st,
                )
            if target_q.startswith(("http://", "https://")):
                img_path, desc = download_image_url(target_q, label="direct")
            else:
                img_path, desc = search_and_download_image(target_q)
            if img_path is not None and img_path.is_file():
                return BotResponse(
                    should_reply=True,
                    text=f"🖼️ {desc}",
                    sticker_path=img_path,
                    sticker_url=sticker_manager.to_web_url(img_path),
                    mood="happy",
                    status=st,
                )
            return BotResponse(should_reply=True, text=f"😵 {desc}", mood="angry", status=st)

        if cmd in ("/待确认", "待确认"):
            st = pet_engine.get_status()
            items = list_pending_actions(group_id)
            if not items:
                return BotResponse(should_reply=True, text="🛡️ 当前群里没有待确认的高危操作", mood="happy", status=st)
            now_ts = time.time()
            lines = ["⚠️ 【本群待二次确认操作】"]
            for it in items:
                ttl_left = max(0, int(float(it.get("expires_at") or now_ts) - now_ts))
                lines.append(
                    f"• 码 `{it.get('code')}`｜发起人：{it.get('sender')}｜剩 {ttl_left}s｜{str(it.get('preview') or '')[:45]}"
                )
            lines.append("回复 `/确认 码`（或 `确认 码`）执行，`/取消 码`（或 `取消 码`）放弃。")
            return BotResponse(should_reply=True, text="\n".join(lines), mood="smug", status=st)

        confirm_match = re.match(
            r"^(?:(?:/确认执行|确认执行|/确认)\s*([A-Za-z0-9]{0,8})|确认\s+([A-Za-z0-9]{4,5}))$",
            cmd,
        )
        if confirm_match:
            st = pet_engine.get_status()
            code_arg = (confirm_match.group(1) or confirm_match.group(2) or "").strip()
            item, pop_msg = pop_pending_action(group_id, code_arg)
            if item is None:
                return BotResponse(should_reply=True, text=pop_msg, mood="smug", status=st)
            result_text, attach_path = _execute_confirmed_action(group_id, sender, item)
            return BotResponse(
                should_reply=True,
                text=result_text,
                sticker_path=attach_path,
                mood="happy",
                status=st,
            )

        cancel_match = re.match(
            r"^(?:(?:/取消|/拒绝)(?:\s+([A-Za-z0-9]{0,8}))?|取消\s+([A-Za-z0-9]{4,5}))$",
            cmd,
        )
        if cancel_match:
            st = pet_engine.get_status()
            code_arg = (cancel_match.group(1) or cancel_match.group(2) or "").strip()
            ok_cancel, cancel_msg = cancel_pending_action(
                group_id,
                code_arg,
                requester=sender,
                is_requester_owner=True,
            )
            return BotResponse(
                should_reply=True,
                text=cancel_msg,
                mood="happy" if ok_cancel else "smug",
                status=st,
            )

        return None

    def _caption_image_async(self, group_id: str, image_path: Path, summary: str = "") -> None:
        """后台静默生成图片摘要并写回 SQLite 历史，不阻塞聊天主流程。

        summary 已经拿到（纯图判定时顺带识过图）就直接写，不再花一次视觉调用。
        """
        if not image_path.is_file():
            return
        # 微信实况图（wxgf）本机解不开：不管有没有视觉密钥都先写一句占位，
        # 免得历史里留一条空 content（2026-12-05 19:49、12-06 21:51 两次都是空），
        # 后面有人问起这张图她只能装失忆。
        if not summary and is_undecodable_image(image_path):
            logger.info("🙈 %s 是实况图，历史里写一句占位（不花视觉调用）", image_path.name)
            pet_engine.update_history_content_by_image(
                group_id, str(image_path), UNDECODABLE_IMAGE_NOTE
            )
            return
        if not summary and not settings.ZHIPU_API_KEY:
            return
        if summary:
            pet_engine.update_history_content_by_image(group_id, str(image_path), summary)
            return

        def _worker() -> None:
            try:
                text = brain.summarize_image(image_path)
                if text:
                    pet_engine.update_history_content_by_image(group_id, str(image_path), text)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # L5 纯图：抽中了还要问一句「她到底有没有话说」
    # ------------------------------------------------------------------

    def _image_roast_quota_ok(self) -> bool:
        now = time.time()
        self._image_roast_ts = [t for t in self._image_roast_ts if now - t < 3600]
        return len(self._image_roast_ts) < settings.IMAGE_REPLY_MAX_PER_HOUR

    def _note_image_burst(self, group_id: str, sender: str, now: float) -> int:
        """记一张这个人刚发的图，返回 90 秒内他此前发过几张（用来判断是不是在刷图）。"""
        key = (group_id, (sender or "").strip().lower())
        window = max(30, settings.IMAGE_REPLY_BURST_SEC)
        prior = [t for t in self._image_burst.get(key, []) if now - t <= window]
        self._image_burst[key] = (prior + [now])[-6:]
        return len(prior)

    def _worth_roasting_image(
        self, group_id: str, sender: str, image_path: Path, prior_images: int = 0
    ) -> tuple[bool, str, str]:
        """纯图要不要接一句。返回 (要不要, 图里是什么, 理由)。

        老逻辑是「抽中 35% 就直接进回复」，模型拿到的指令是「简短吐槽或接梗」，
        于是它照着识别结果复述一遍——群里看到的是图片说明，不是人在说话，
        而且不管什么图都会说（风景、自拍、工作截图一样念）。
        现在抽中之后还有三道闸：同人连发不逐张接、每小时限次、以及让模型自己判断
        「这张图她有没有话说」；判不出来或没话说就不出声，图照样先写进历史。
        """
        now = time.time()
        if prior_images >= 1:
            logger.info(
                "🎬 %s 在 %d 秒内连发图片（第 %d 张），这张不接",
                sender,
                settings.IMAGE_REPLY_BURST_SEC,
                prior_images + 1,
            )
            return False, "", "同人连发"
        if not self._image_roast_quota_ok():
            logger.info(
                "🎬 这一小时已经接了 %d 次纯图，这张不接", settings.IMAGE_REPLY_MAX_PER_HOUR
            )
            return False, "", "本小时额度用完"

        recent = pet_engine.get_recent_history(group_id, limit=6)
        lines = [
            f"{settings.BOT_NAME if m.get('role') == 'assistant' else m.get('sender', '')}："
            f"{(m.get('content') or '')[:40]}"
            for m in recent
            if (m.get("content") or "").strip()
        ]
        try:
            ok, summary, why = brain.judge_image_worthy(image_path, sender=sender, recent_lines=lines)
        except Exception as exc:  # noqa: BLE001 - 判定挂了就当没话说
            logger.warning("纯图判定异常，按没话说处理: %s", exc)
            return False, "", "判定异常"
        if ok:
            self._image_roast_ts.append(now)
        return ok, summary, why

    def _pick_referenced_image(
        self,
        group_id: str,
        sender: str,
        text: str,
        now: float,
        quoted_sender: str = "",
        *,
        max_age_sec: float | None = None,
    ) -> tuple[Path | None, str]:
        """从本群近期 SQLite 历史图片中智能定位群友提到的图片（支持跨人问图、序号问图、引用图片、连续追问）。"""
        recent_imgs = pet_engine.get_recent_images(group_id, limit=8)
        if max_age_sec is not None:
            recent_imgs = [item for item in recent_imgs if now - item["created_ts"] <= max_age_sec]
        if not recent_imgs:
            return None, ""

        clean = (text or "").strip()
        visual_cues = (
            "图", "截图", "截屏", "照片", "战绩", "上面", "刚才", "这张", "那张",
            "看", "识别", "提取", "翻译", "解析", "点评", "吐槽", "啥意思", "写着啥", "几杠几",
        )
        has_visual_cue = any(k in clean for k in visual_cues) or bool(_IMAGE_REFERENCE.search(clean))

        # 1. 明确按序号指代历史图片（如“倒数第二张”“第2张”“上一张”）
        req_idx: int | None = None
        if any(k in clean for k in ("第2张", "第二张", "倒数第二张", "前一张", "上一张")):
            req_idx = 2
        elif any(k in clean for k in ("第3张", "第三张", "倒数第三张")):
            req_idx = 3
        elif any(k in clean for k in ("第4张", "第四张", "倒数第四张")):
            req_idx = 4
        else:
            m_idx = re.search(r"第\s*([1-8])\s*张", clean)
            if m_idx:
                req_idx = int(m_idx.group(1))

        if req_idx is not None and 1 <= req_idx <= len(recent_imgs):
            item = recent_imgs[req_idx - 1]
            if (now - item["created_ts"]) <= 1800:
                return Path(item["image_path"]), item["sender"]

        # 2. 微信引用了某人的图片消息：优先锁定该发送者的最新图片（30 分钟有效）
        norm_quoted = (quoted_sender or "").strip().lower()
        if norm_quoted:
            for item in recent_imgs:
                if item["sender"].strip().lower() == norm_quoted and (now - item["created_ts"]) <= 1800:
                    return Path(item["image_path"]), item["sender"]
            if (now - recent_imgs[0]["created_ts"]) <= 1800:
                return Path(recent_imgs[0]["image_path"]), recent_imgs[0]["sender"]

        # 3. 当前发送者自己发的图（45 秒内无条件关联；5 分钟内带看图词关联）
        norm_sender = (sender or "").strip().lower()
        for item in recent_imgs:
            if item["sender"].strip().lower() == norm_sender:
                age = now - item["created_ts"]
                if age <= 45 or (age <= 300 and has_visual_cue):
                    return Path(item["image_path"]), item["sender"]
                break

        # 4. 跨人问图：群里任意成员 10 分钟内发过图，且当前问题含看图词
        latest = recent_imgs[0]
        age = now - latest["created_ts"]
        if (age <= 600 and has_visual_cue) or (age <= 45 and _IMAGE_QUESTION.search(clean)):
            return Path(latest["image_path"]), latest["sender"]

        return None, ""

    def _wait_for_image(self, group_id: str, sender: str, text: str, now: float,
                        defer_voice: bool, allow_voice: bool) -> bool:
        if not any(f"@{name}".casefold() in text.casefold() for name in self._name_prefixes()):
            return False
        body = self._strip_trigger(text)
        if body and not _IMAGE_QUESTION.search(body):
            return False
        looks_back = any(word in body for word in ("刚才", "上面", "上一张", "前一张", "倒数"))
        image, _ = self._pick_referenced_image(
            group_id, sender, text, now, max_age_sec=None if looks_back else 45,
        )
        if image is not None:
            return False
        key = (group_id, sender)
        with self._pending_lock:
            previous = self._pending_image_questions.get(key)
            if previous is not None:
                if now >= previous.due:
                    return False
                if text not in previous.texts and len(previous.texts) < 6:
                    previous.texts.append(text)
                return True
            self._pending_image_questions[key] = PendingImageQuestion(
                [text], now + IMAGE_QUESTION_WAIT_SEC, defer_voice, allow_voice,
            )
        logger.info("[%s] 等同一群友补发图片", group_id)
        return True

    def note_following_image(self, group_id: str, sender: str) -> None:
        """占住已在等待窗内到达的图，给微信解密留出有限时间。"""
        now = time.time()
        with self._pending_lock:
            question = self._pending_image_questions.get((group_id, sender))
            if question is not None and now < question.due and not question.downloading:
                question.due = now + IMAGE_DOWNLOAD_WAIT_SEC
                question.downloading = True

    def _reply_to_image_question(self, group_id: str, sender: str, question: PendingImageQuestion,
                                 now: float, image_path: Path | None = None) -> BotResponse:
        self._cancel_pending(group_id)
        text = "\n".join(part for raw in question.texts if (part := self._strip_trigger(raw)))
        if not text and image_path is not None:
            text = "看看我刚发的这张图。"
        response = self._compose_reply(
            group_id=group_id, sender=sender, text=text, quoted_sender="",
            now=now, image_path=image_path, allow_image_lookup=False, history_strip=question.texts,
        )
        if question.allow_voice and response.should_reply and response.text and voice_tts.VOICE_REQUEST.search(text):
            response.add_voice(deferred=question.defer_voice)
        return response

    def handle_message(
        self,
        group_id: str,
        sender: str,
        text: str = "",
        image_path: Path | None = None,
        force_trigger: bool = False,
        quoted_sender: str = "",
        *,
        defer_voice: bool = False,
        allow_voice: bool = True,
        wait_for_following_image: bool = False,
    ) -> BotResponse:
        now = time.time()
        clean_text = (text or "").strip()

        # 1. 记录群友发来的消息 + 更新情绪惯性状态机
        # 先取旧值：下面的赋值会覆盖它，而 L2.5 兴趣判定需要「距上一条消息隔了多久」
        prev_activity_ts = self._last_group_activity_ts.get(group_id, 0.0)
        self._last_group_activity_ts[group_id] = now
        # 兴趣判定看人的动静（她自己的简报不算），见 __init__ 里 _last_human_ts 的说明
        prev_human_ts = self._last_human_ts.get(group_id) or prev_activity_ts
        self._last_human_ts[group_id] = now
        if clean_text:
            emotion_sm.on_user_message(group_id, clean_text)
        if clean_text or image_path:
            pet_engine.append_history(
                group_id=group_id,
                sender=sender,
                role="user",
                content=clean_text,
                image_path=str(image_path) if image_path else None,
            )

        # 1.5 还在等她开口（开口前短去抖）：这条直接并进上一轮，一起看一起答。
        #     图片也算——否则「@ 问一句 + 隔两秒发图」会被拆成两轮：先按没图答一遍，
        #     再按纯图答一遍（2026-12-03 18:42 就是这个走向）。
        if settings.ENABLE_REPLY_SETTLE and self._merge_into_pending_reply(
            group_id, sender, clean_text, image_path, now
        ):
            return BotResponse(should_reply=False)

        # 2. 如果是图片消息，记录缓存、偷小梗图；不主动回复时也在后台静默生成图片摘要写入历史
        image_only_wake = False
        vision_note = ""
        if image_path is not None and image_path.is_file():
            self._recent_group_images[(group_id, sender)] = (image_path, now)
            sticker_manager.maybe_steal_meme(image_path)
            prior_images = self._note_image_burst(group_id, sender, now)
            if not clean_text:
                key = (group_id, sender)
                with self._pending_lock:
                    question = self._pending_image_questions.get(key)
                    if question is not None and now < question.due:
                        del self._pending_image_questions[key]
                    else:
                        question = None
                if question is not None:
                    logger.info("[%s] 将补发的图片与点名提问合为一轮", group_id)
                    return self._reply_to_image_question(group_id, sender, question, now, image_path)
            # 群里单纯发了张图没带文字：不是「抽中就念图」，而是先抽、再问她有没有话说
            if not clean_text:
                if force_trigger:
                    # 被 @ / 点名叫了，就是在跟她说话，不用再判值不值得
                    image_only_wake = True
                else:
                    image_reply_prob = tuning.get_float(
                        "IMAGE_REPLY_PROB", settings.AUTO_ROAST_IMAGE_PROB
                    )
                    if random.random() >= image_reply_prob:
                        self._caption_image_async(group_id, image_path)
                        return BotResponse(should_reply=False)
                    ok, vision_note, why = self._worth_roasting_image(
                        group_id, sender, image_path, prior_images
                    )
                    if not ok:
                        logger.info("🎬 纯图这轮不接（%s），只留摘要", why)
                        self._caption_image_async(group_id, image_path, summary=vision_note)
                        return BotResponse(should_reply=False)
                    image_only_wake = True

        # 只要本群有挂起的判定，就把停顿时钟往后推：群里还在连着说话就不判
        self._touch_pending(group_id, now, clean_text, sender)

        # 3. 优先处理快捷养成指令
        if clean_text:
            cmd_resp = self._handle_command(
                group_id, sender, clean_text, defer_voice=defer_voice, allow_voice=allow_voice,
            )
            if cmd_resp is not None:
                self._cancel_pending(group_id)
                # 命令回复落库但标成 command：模板话术和命令里别的 LLM 写的正文
                # （/简报 /总结 /写日记 /dsh…）不是她的语言，不能算「她说过」，
                # 后续 L3 注入、人格评判、夜间 L1/L2 素材都会按 source 把它剔掉。
                pet_engine.append_history(
                    group_id=group_id,
                    sender=settings.BOT_NAME,
                    role="assistant",
                    content=cmd_resp.text,
                    sticker_url=cmd_resp.sticker_url,
                    source=SOURCE_COMMAND,
                )
                return cmd_resp

        # 3.5 群里甩了链接：不等她决不决定回话，静默派后台任务去读懂它。
        #     结果只走 L3 注文，不占回复额度、不回占位、不在群里播报。
        if clean_text and settings.TOOL_LINK_ENABLED:
            try:
                self._handle_group_links(group_id, sender, clean_text)
            except Exception as exc:
                logger.warning("[%s] 链接理解调度异常（不影响聊天）: %s", group_id, exc)

        # 4. 判断文本消息是否触发大肥鱼（L1：@唤名 或 以名字开头）
        triggered = self._is_triggered(group_id, clean_text, force_trigger=force_trigger)
        interest_angle = ""
        if (
            wait_for_following_image and triggered and image_path is None and not quoted_sender
            and self._wait_for_image(group_id, sender, clean_text, now, defer_voice, allow_voice)
        ):
            self._cancel_pending(group_id)
            return BotResponse(should_reply=False)

        if image_path is None and not triggered:
            followup_ok, is_quoted = self._followup_gate(group_id, clean_text, quoted_sender)
            if is_quoted:
                # 引用我的消息是零成本强信号，不参与去抖，立刻醒
                logger.info("🎯 L2 零成本唤醒：引用了 %s 的消息", (quoted_sender or "").strip())
                triggered = True
            else:
                kind, gap_desc = "", ""
                if followup_ok:
                    kind = "l2"
                elif clean_text:
                    interest_ok, gap_desc = self._interest_gate(group_id, clean_text, now, prev_human_ts)
                    if interest_ok:
                        kind = "interest"

                if kind and settings.ENABLE_TRIGGER_DEBOUNCE:
                    # 连发场景：先登记，等这一波说完（停顿）再由适配器触发判定
                    self._defer_trigger(
                        group_id,
                        kind,
                        sender,
                        clean_text,
                        quoted_sender,
                        gap_desc,
                        now,
                        gap_sec=now - prev_human_ts,
                    )
                    return BotResponse(should_reply=False)

                if kind == "interest":
                    interest_angle = self._interest_judge(group_id, sender, clean_text, gap_desc)
                    triggered = bool(interest_angle)
                elif kind == "l2":
                    triggered = self._followup_judge(group_id, sender, clean_text)
                    if not triggered and clean_text:
                        # L2 说「不是在接我话」之后，再把机会还给 L2.5：
                        # 冷场后重新开的话题本来就该由兴趣判定接手，不能被 L2 的 NO 直接吞掉
                        interest_ok, gap_desc = self._interest_gate(
                            group_id, clean_text, now, prev_human_ts
                        )
                        if interest_ok:
                            interest_angle = self._interest_judge(group_id, sender, clean_text, gap_desc)
                            triggered = bool(interest_angle)

        if image_path is None and not triggered:
            return self._maybe_proactive_chime_in(group_id, sender, clean_text, now)

        # 已经决定正式回复，作废本群可能还挂着的判定，避免二次发言
        self._cancel_pending(group_id)

        # 开口前短去抖：先等这一口气说完（REPLY_SETTLE_SEC），期间新到的文字并进同一句、
        # 新到的图挂到这一轮。由 pop_due_triggers 到点发车，发送时补回打字停顿。
        # 引用我的消息是零成本强信号，不在这里等。
        if settings.ENABLE_REPLY_SETTLE and not quoted_sender:
            self._defer_reply(
                group_id=group_id,
                sender=sender,
                text=clean_text,
                now=now,
                interest_angle=interest_angle,
                image_path=image_path,
                image_only=image_only_wake,
                vision_note=vision_note,
                defer_voice=defer_voice,
                allow_voice=allow_voice,
                voice_request=bool(voice_tts.VOICE_REQUEST.search(clean_text))
                and (
                    force_trigger
                    or any(f"@{name}".lower() in clean_text.lower() for name in self._name_prefixes())
                ),
            )
            return BotResponse(should_reply=False)

        response = self._compose_reply(
            group_id=group_id,
            sender=sender,
            text=clean_text,
            quoted_sender=quoted_sender,
            now=now,
            interest_angle=interest_angle,
            image_path=image_path,
            image_only=image_only_wake,
            vision_note=vision_note,
        )
        if (
            allow_voice
            and response.should_reply
            and response.text
            and voice_tts.VOICE_REQUEST.search(clean_text)
            and (force_trigger or any(f"@{name}".lower() in clean_text.lower() for name in self._name_prefixes()))
        ):
            response.add_voice(deferred=defer_voice)
        return response

    # ------------------------------------------------------------------
    # 链接理解：消息入口静默判定 → 后台读懂 → 只留 L3 注文
    # ------------------------------------------------------------------

    def _link_decision_for(self, group_id: str, text: str) -> dict | None:
        """取入口那次判定的结果（用完即删），避免 _compose_reply 再调一次模型。"""
        cached = self._link_decision.get(group_id)
        if not cached:
            return None
        cached_text, decision, ts = cached
        self._link_decision.pop(group_id, None)
        if cached_text != text or time.time() - ts > 90:
            return None
        return decision

    def _handle_group_links(self, group_id: str, sender: str, text: str) -> None:
        """消息里带链接：入口静默判定 + 静默派单，结果走 L3，不打断聊天。"""
        urls = link_reader.extract_urls(text, settings.TOOL_LINK_MAX_PER_MSG)
        if not urls:
            self._flush_queued_links(group_id, sender)
            return
        urls = self._link_limiter.fresh(group_id, urls)
        if not urls:
            return
        if not settings.ENABLE_TOOL_ROUTER or not settings.has_valid_api_key:
            return

        recent = pet_engine.get_recent_history(group_id, limit=6)
        try:
            decision = brain.judge_tool_need(sender, text, recent, link_urls=urls)
        except Exception as exc:
            logger.warning("[%s] 链接判定异常: %s", group_id, exc)
            return
        metrics.record("tool_router", group_id, bool(decision.get("need")))

        # 留给 _compose_reply：kind=work 走原派活路径；kind=link 别再判一次、也别回占位
        self._link_decision[group_id] = (text, decision, time.time())
        if not decision.get("need"):
            return
        if str(decision.get("kind") or "link") == "work":
            logger.info("[%s] 🔗 链接消息被判成派活，交回 _compose_reply 走原路径", group_id)
            return
        if self._link_limiter.is_busy(group_id):
            logger.info("[%s] 已有链接任务在跑，先排队：%s", group_id, urls)
            self._link_limiter.queue(group_id, urls)
            return
        self._dispatch_link_job(group_id, sender, urls, str(decision.get("task") or ""))

    def _dispatch_link_job(
        self, group_id: str, sender: str, urls: list[str], task: str
    ) -> None:
        if not urls:
            return
        clean_task = (task or "").strip() or (
            "读懂群友发的链接，用一两句话说明它讲了什么：" + "、".join(urls[:2])
        )
        ok, payload = submit_dsh_job(
            group_id=group_id, sender=sender, task=clean_task, kind="link", urls=urls
        )
        if not ok:
            logger.warning("[%s] 派链接理解任务失败: %s", group_id, payload)
            return
        self._link_limiter.mark_seen(group_id, urls)
        self._link_limiter.mark_running(group_id, settings.TOOL_LINK_TIMEOUT_SEC)
        job_id = str(payload.get("job_id") or "") if isinstance(payload, dict) else ""
        logger.info(
            "[%s] 🔗 已静默派链接理解任务 job=%s urls=%d（不回占位、不播报）",
            group_id,
            job_id,
            len(urls),
        )

    def _flush_queued_links(self, group_id: str, sender: str) -> None:
        """上一条消息时本群正在读链接，攒下的 URL 趁下一条消息补派。"""
        if self._link_limiter.is_busy(group_id):
            return
        queued = self._link_limiter.pop_queued(group_id)
        fresh = self._link_limiter.fresh(group_id, queued)
        if fresh:
            self._dispatch_link_job(
                group_id, sender, fresh[: settings.TOOL_LINK_MAX_PER_MSG], ""
            )

    def on_link_job_done(self, group_id: str) -> None:
        """巡检发现链接任务收尾时放开本群并发（排队链接等下一条消息补派）。"""
        self._link_limiter.release((group_id or "").strip())

    # ------------------------------------------------------------------
    # 工具路由：小模型判「要不要派活」→ DSH 后台干活 → 群里先回一句模板占位
    # ------------------------------------------------------------------

    def _dsh_busy(self, group_id: str) -> dict | None:
        """本群是否有 DSH 任务还在后台跑；任务结束或超时后自动清理记录。"""
        info = self._dsh_running.get(group_id)
        if not info:
            return None
        if time.time() > float(info.get("deadline") or 0.0):
            self._dsh_running.pop(group_id, None)
            return None
        try:
            jobs = list_dsh_jobs(group_id=group_id, limit=6)
        except Exception:
            return info
        job_id = str(info.get("job_id") or "")
        cur = next((j for j in jobs if str(j.get("job_id") or "") == job_id), None)
        if cur is None or str(cur.get("status")) in ("done", "timeout", "error"):
            self._dsh_running.pop(group_id, None)
            return None
        info["elapsed"] = int(time.time() - float(info.get("since") or time.time()))
        return info

    def _bg_note(self, group_id: str) -> str:
        """给模型补一句「后台这活是谁的」：还在跑就说在跑，刚跑完就说刚跑完。"""
        info = self._dsh_busy(group_id)
        if info:
            task = str(info.get("task") or "")[:60]
            return (
                f"【后台工作中】你刚把「{task}」派给执行助手了，现在还在后台跑"
                f"（已 {int(info.get('elapsed') or 0)} 秒）。\n"
                "别重复派活，也别说“我这就去做”；有人问进度就照实说还在弄，问别的正常聊。"
            )

        done = self._recent_done_job(group_id)
        if not done:
            return ""
        when = time.strftime("%H:%M", time.localtime(float(done.get("at") or 0.0)))
        note = f"【你自己刚干完的活】{when} 你已经自己把「{done.get('task')}」干完了"
        status = str(done.get("status") or "done")
        if status != "done":
            note += "（没弄成）"
        summary = str(done.get("summary") or "").strip()
        if summary:
            note += f"，结果：{summary}"
        files = done.get("artifacts") or []
        if files:
            note += f"，产出：{'、'.join(files)}"
        return (
            note + "。\n"
            "这活从头到尾是你自己干的，群友只是提了这个需求。有人喊累、抱怨忙的时候，"
            "别把这件活说成是他干的，也别拿群里的消息量往某个人头上安——你不清楚他在忙什么，"
            "就顺口关心一句或问一嘴，别替人家编今天干了啥。"
        )

    def note_job_delivered(self, group_id: str, done: dict, spoken: str = "") -> None:
        """
        记下「这个群刚干完什么活」，供后面几轮的回复判断归属。

        没这条记录时，模型在 L3 里只看到一条自己说过的「整理今天群里的会话 → 本群 249 条
        消息…」，会把它当成一段群聊背景；这时群友来一句「累死爹了」，它就把 249 条消息
        算到人家头上，回出「这活儿确实磨人，一天二百多条消息捋下来」——活明明是它自己干的。
        """
        self._dsh_running.pop(group_id, None)
        self._dsh_done[group_id] = {
            "job_id": str(done.get("job_id") or ""),
            "task": str(done.get("task") or "").strip()[:60],
            "status": str(done.get("status") or "done"),
            "summary": " ".join(str(done.get("summary") or "").split())[:120],
            "artifacts": [Path(str(p)).name for p in (done.get("_artifacts") or [])][:3],
            "spoken": (spoken or "").strip()[:100],
            "at": time.time(),
        }

    def _recent_done_job(self, group_id: str) -> dict | None:
        info = self._dsh_done.get(group_id)
        if not info:
            return None
        if time.time() - float(info.get("at") or 0.0) > DSH_DONE_NOTE_TTL_SEC:
            self._dsh_done.pop(group_id, None)
            return None
        return info

    def _route_tool_task(self, group_id: str, sender: str, text: str, *, image_summary: str = "") -> str:
        """
        让轻量判定器决定这句话要不要派活，需要就异步交给后台，返回任务描述。

        含链接的消息在 handle_message 入口已判过一次（_handle_group_links），
        这里直接复用结果：kind=link 的一律不回占位、不派第二单；kind=work 的照旧派活。
        其余三道前置条件不变：闸门字数 / 后台可用性 / 本群是否已有任务在跑。
        """
        if not settings.ENABLE_TOOL_ROUTER:
            return ""
        body = (text or "").strip()

        cached = self._link_decision_for(group_id, body)
        if cached is not None:
            if not cached.get("need") or str(cached.get("kind") or "") == "link":
                return ""
            if self._dsh_busy(group_id):
                return ""
            return self._dispatch_work_job(group_id, sender, str(cached.get("task") or ""), image_summary=image_summary)

        if len(body) < tuning.get_int("TOOL_ROUTER_MIN_CHARS", settings.TOOL_ROUTER_MIN_CHARS):
            return ""
        ok_dsh, _detail = is_dsh_available()
        if not ok_dsh:
            return ""
        if self._dsh_busy(group_id):
            logger.info("[%s] 后台已有任务在跑，这句不再派活", group_id)
            return ""

        # 10 条而不是 6 条：判定器要靠上下文把「这个」「那台」补成实体（见 brain.judge_tool_need）
        recent = pet_engine.get_recent_history(group_id, limit=10)
        try:
            decision = brain.judge_tool_need(sender, body, recent, image_summary=image_summary)
        except Exception as exc:
            logger.warning("[%s] 工具路由判定异常: %s", group_id, exc)
            return ""
        # 夜间复盘要靠这个看派活率：真发给模型才算一次，被闸门挡掉的不计
        metrics.record("tool_router", group_id, bool(decision.get("need")))
        if not decision.get("need"):
            return ""
        return self._dispatch_work_job(group_id, sender, str(decision.get("task") or ""), image_summary=image_summary)

    def _job_group_context(self, group_id: str) -> tuple[str, list[str]]:
        """给后台工具带一份「这句话到底在说什么」。

        2026-12-03 18:43 现场：群友 @ 一句「去网上搜一下」，派活只把这句话交过去，
        工具既看不到那张配置截图、也不知道「这个」指什么，只能回
        「工作区里没有那张截图，我看不到群聊里的图片」。
        所以派活时补两样：最近一段群聊（谁说了什么、她刚答了什么）+ 近 15 分钟的图。
        """
        lines: list[str] = []
        try:
            for m in pet_engine.get_recent_history(group_id, limit=12):
                who = settings.BOT_NAME if m.get("role") == "assistant" else (m.get("sender") or "群友")
                content = " ".join((m.get("content") or "").split())
                if not content and m.get("image_path"):
                    content = "[发了一张图片]"
                if not content:
                    continue
                lines.append(f"{who}：{content[:120]}")
        except Exception as exc:  # noqa: BLE001 - 拿不到上下文照样派活
            logger.warning("[%s] 组装派活上下文失败: %s", group_id, exc)
        images: list[str] = []
        now = time.time()
        try:
            for item in pet_engine.get_recent_images(group_id, limit=4):
                if now - float(item.get("created_ts") or 0.0) > 900:
                    continue
                path = str(item.get("image_path") or "").strip()
                if path and Path(path).is_file():
                    images.append(path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] 取派活参考图失败: %s", group_id, exc)
        return "\n".join(lines[-12:]), images

    def _dispatch_work_job(self, group_id: str, sender: str, task: str, *, image_summary: str = "") -> str:
        """真正派一单「干活」任务，供两条判定路径共用。"""
        task = (task or "").strip()[:400]
        if not task:
            return ""
        if looks_like_self_modify(task):
            logger.warning(
                "[%s] 🚫 拒绝派活：任务在动大肥鱼自己的项目/人格，留给夜间复盘和主人 → %s",
                group_id,
                task[:80],
            )
            return ""
        group_context, ref_images = self._job_group_context(group_id)
        ok, payload = submit_dsh_job(
            group_id=group_id,
            sender=sender,
            task=task,
            image_summary=image_summary,
            group_context=group_context,
            ref_images=ref_images,
        )
        if not ok:
            logger.warning("[%s] 派活给执行助手失败: %s", group_id, payload)
            return ""
        job_id = str(payload.get("job_id") or "") if isinstance(payload, dict) else ""
        self._dsh_running[group_id] = {
            "job_id": job_id,
            "task": task,
            "sender": sender,
            "since": time.time(),
            "deadline": time.time() + settings.DSH_TIMEOUT_SEC + 60,
        }
        logger.info(
            "🧰 已派活给执行助手 [%s] job=%s 上下文 %d 字 / 参考图 %d 张 任务=%s",
            group_id,
            job_id,
            len(group_context),
            len(ref_images),
            task[:80],
        )
        return task

    def report_job_result(self, group_id: str, done: dict) -> BotResponse | None:
        """
        后台 DSH 任务跑完后，让大肥鱼用自己的口吻在群里说一句。

        以前这里是直接把 `format_job_delivery()` 拼的机械文本发群——markdown 星号反引号
        原样露出、Windows 路径大段摆在正文里，失败时还是 `dsh: session "dfy-xxx" does
        not exist` 这种英文报错。现在机械信息全落到 txt 附件（不经过模型），聊天部分
        交给大肥鱼：她看得到结果摘要，也看得到产出文件清单，用平时说话的方式交代一句。

        返回 None 表示播报生成失败（没 key / 模型返空 / 异常），调用方退回发机械汇报。
        """
        sender = str(done.get("sender") or "").strip() or settings.BOT_NAME
        task = str(done.get("task") or "").strip()
        summary = str(done.get("summary") or "").strip()
        status = str(done.get("status") or "done")
        duration = done.get("duration_sec", 0)
        artifacts = done.get("_artifacts") or []
        report_path = str(done.get("_report_path") or "")

        label = {"done": "完成", "timeout": "超时"}.get(status, "执行异常")
        task_line = (task[:120] + "…") if len(task) > 120 else task
        lines = [
            "【后台任务结果】你之前派给执行助手的活已经跑完了，现在要跟群里说一声。",
            f"派活的人：{sender}",
            f"任务：{task_line}",
            f"状态：{label}（耗时 {duration} 秒）",
            f"结果摘要：\n{summary[:700] if summary else '(执行助手没给摘要)'}",
        ]
        if artifacts:
            names = "、".join(Path(str(p)).name for p in artifacts[:5])
            lines.append(f"产出文件：{names}（这些我会连同任务报告一起自动发到群里，你不用再发，也别念文件路径）")
        elif report_path:
            lines.append("产出文件：无（任务报告 txt 会自动发到群里，你不用再发）")

        if status == "done":
            lines.append(
                "怎么说：用你自己的口吻说 1~2 句，交代清做成了什么、结果在哪里；"
                "顺着摘要说，别编摘要里没有的东西，别提“执行助手”“后台任务”这种词，"
                "别用 Markdown、别贴代码块、别列长清单，就当普通群聊回一句。"
                "摘要里如果带 1. 2. 3. 的编号、C:\\ 这种路径、文件名、命令行，"
                "一律别抄进群里——群里只要结果，文件反正是自动发过去的。"
            )
        else:
            lines.append(
                "怎么说：用你自己的口吻说 1~2 句，老实说没弄成、卡在哪一步（把英文报错翻译成人话），"
                "别道歉超过一次，别找借口，别用 Markdown，别把报错原文和路径抄进群里。"
            )

        job_report = "\n".join(lines)
        try:
            brain_reply = brain.reply(
                sender="系统",
                text="后台任务已经跑完，请按下面这块要求，用你自己的口吻在群里说 1~2 句。",
                status=pet_engine.get_status(),
                user_affinity=pet_engine.get_user_affinity(group_id, sender),
                recent_history=pet_engine.list_history(group_id),
                group_id=group_id,
                job_report=job_report,
            )
        except Exception as exc:
            logger.warning("[%s] 生成后台任务播报失败: %s", group_id, exc)
            return None
        text = (brain_reply.text or "").strip()
        # reply() 在模型返空时会塞一句「网卡了一下 刚才说啥来着」的闲聊兜底，
        # 拿来当任务播报会把群友看懵，这种一律退回发机械汇报。
        if not text or "网卡了一下" in text or "工具跑完一轮了" in text:
            logger.warning("[%s] 后台任务播报无效（空内容或兜底文案），退回发机械汇报", group_id)
            return None
        # 播报不是回复某个人：模型偶尔会带「@某某：」前缀或 markdown 记号，清掉再发
        text = re.sub(r"^@[\s:：]{0,3}\S{0,12}[：:]\s*", "", text).strip()
        text = text.replace("**", "").replace("`", "").strip()
        if not text:
            return None
        text = humanize_job_announcement(text)
        if not text:
            return None
        logger.info("[%s] 🗣️ 后台任务播报(%d字): %s", group_id, len(text), text[:100])
        return BotResponse(
            should_reply=True,
            text=text,
            mood="happy" if status == "done" else "sleepy",
            status=pet_engine.get_status(),
        )

    def _compose_reply(
        self,
        group_id: str,
        sender: str,
        text: str,
        quoted_sender: str,
        now: float,
        interest_angle: str = "",
        image_path: Path | None = None,
        allow_image_lookup: bool = True,
        history_strip: list[str] | None = None,
        image_only: bool = False,
        vision_note: str = "",
    ) -> BotResponse:
        """
        「已决定回复」之后的统一流程：关联图片 → 调大脑 → 养成记账 → 挑表情包 → 写历史。

        被 handle_message（@唤醒/追认/兴趣接话）和 pop_due_triggers（停顿后判定）共用，
        保证两条入口的统计、表情包、历史落库行为完全一致。
        """
        # 先定位引用的图片。日常问图由视觉回复，明确要求交付文件时才带摘要派活。
        effective_image = image_path
        image_sender = sender if effective_image is not None else ""
        if effective_image is None and allow_image_lookup and not interest_angle:
            effective_image, image_sender = self._pick_referenced_image(
                group_id=group_id, sender=sender, text=text, now=now, quoted_sender=quoted_sender,
            )
        prompt_text = self._strip_trigger(text)
        if not effective_image and not interest_angle and _IMAGE_REFERENCE.search(prompt_text):
            hint = "没看到你说的那张图，再发一次？"
            pet_engine.append_history(group_id=group_id, sender=settings.BOT_NAME, role="assistant", content=hint)
            self._last_bot_reply_ts[group_id] = now
            return BotResponse(should_reply=True, text=hint, status=pet_engine.get_status())

        image_question = effective_image is not None and (
            image_path is not None or quoted_sender or _IMAGE_QUESTION.search(prompt_text)
        )
        if not interest_angle and not image_only:
            image_summary = ""
            if image_question and _IMAGE_ARTIFACT.search(prompt_text) and settings.ENABLE_TOOL_ROUTER:
                image_summary = brain.summarize_image(effective_image, question=prompt_text) or ""
                if image_summary:
                    vision_note = image_summary
            routed_task = (
                self._route_tool_task(group_id, sender, text, image_summary=image_summary)
                if not image_question or image_summary
                else ""
            )
            if routed_task:
                ack = random.choice(DISPATCH_ACKS)
                logger.info(
                    "[%s] 🧰 已派活，回占位（不写 L3）：%s｜任务=%s", group_id, ack, routed_task[:60]
                )
                return BotResponse(
                    should_reply=True, text=ack, mood="happy", status=pet_engine.get_status()
                )

        # 一旦被正式触发，适当消耗社交电量并重置计数
        self._unanswered_count[group_id] = 0
        heartflow.drain(group_id, amount=25.0)

        # 6. 调用 DeepSeek 多模态大脑（L3 会话层：默认注入整层历史，让参考话语尽可能多）
        status = pet_engine.get_status()
        user_aff = pet_engine.get_user_affinity(group_id, sender)
        if settings.L3_INJECT_ALL:
            recent = pet_engine.list_history(group_id)
        else:
            recent = pet_engine.get_recent_history(group_id, limit=settings.L3_HISTORY_LIMIT + 2)
        # 去抖路径下 text 是「这一波的合并文本」，与历史里已落库的单条重复，
        # 先把这些单条从历史里摘掉，避免模型以为群友把同一句说了两遍
        if history_strip:
            strip_set = {s.strip() for s in history_strip if s and s.strip()}
            recent = [m for m in recent if (m.get("content") or "").strip() not in strip_set]
        brain_reply = brain.reply(
            sender=sender,
            text=prompt_text,
            status=status,
            user_affinity=user_aff,
            recent_history=recent,
            image_path=effective_image,
            group_id=group_id,
            image_sender=image_sender,
            interest_hint=interest_angle,
            # 后台还有活在跑时，告诉她一声，免得重复派活或假装做完了
            bg_note=self._bg_note(group_id),
            # 纯图：她自己看过一遍、也已经认定「有话说」，这里只负责说，不再花一次识图
            image_only=image_only and effective_image is not None,
            vision_note=vision_note if effective_image is not None else "",
        )

        # 将识别到的图片内容摘要回写进历史，后续聊天不会失忆
        if brain_reply.vision_summary and effective_image is not None:
            pet_engine.update_history_content_by_image(
                group_id,
                str(effective_image),
                brain_reply.vision_summary,
            )

        # 6.4 空回复闸门：出口把整轮气泡都撤了（思考链/生活线原文），就当这轮不说话，
        # 不要往历史里塞一条空消息，也不要把空文本交给发送层（2026-12-03 11:03 那次漏思考链）。
        if not brain_reply.bubbles and not (brain_reply.text or "").strip():
            logger.info("🧹 这轮没有一条能发的话，安静过去（不记账、不入库）")
            return BotResponse(should_reply=False, mood=brain_reply.mood or "sleepy", status=status)

        # 6.5 复读闸门：同一句话半小时内说过就别再说一遍
        # （2026-11-27 复盘：同一句「咸蛋黄冰淇淋」连发 4 遍）。放在记账之前，
        # 免得「没说出口的话」也被算成一次发言、把 120 秒粘性窗口顶起来。
        if self._guard_repeat(group_id, brain_reply.text):
            return BotResponse(should_reply=False, mood="sleepy", status=status)

        # 7. 更新养成数值（吃掉 Token = 吃白饭）
        new_status = pet_engine.record_interaction(
            group_id=group_id,
            user_name=sender,
            tokens_used=brain_reply.tokens_used,
            had_image=brain_reply.used_vision,
            hunger_delta=5 if brain_reply.used_vision else 3,
            mood_delta=3 if brain_reply.mood == "happy" else 1,
            exp_delta=12 if brain_reply.used_vision else 8,
            affinity_delta=3 if brain_reply.used_vision else 2,
        )

        # 更新情绪惯性 & 记录最近一次发言时间（激活 120 秒对话粘性窗口）
        emotion_sm.on_bot_reply(group_id, brain_reply.mood)
        self._last_bot_reply_ts[group_id] = time.time()

        # 8. Agent 工具产出的附件（截屏等）是她自己要发的，照发；
        #    表情包只有她写了 `[图:xxx]` 才发，挑完还要过审核，不合格就不发
        sticker_path = None
        if brain_reply.attachment_path and brain_reply.attachment_path.is_file():
            sticker_path = brain_reply.attachment_path
        else:
            sticker_path = self._resolve_sticker(
                brain_reply.mood,
                brain_reply.sticker_request,
                brain_reply.sticker_caption or None,
                context=brain_reply.text,
            )
        sticker_url = sticker_manager.to_web_url(sticker_path)

        pet_engine.append_history(
            group_id=group_id,
            sender=settings.BOT_NAME,
            role="assistant",
            content=brain_reply.text,
            sticker_url=sticker_url,
        )

        return BotResponse(
            should_reply=True,
            text=brain_reply.text,
            bubbles=brain_reply.bubbles,
            sticker_path=sticker_path,
            sticker_url=sticker_url,
            mood=brain_reply.mood,
            status=new_status,
        )

    def _maybe_proactive_chime_in(self, group_id: str, sender: str, text: str, now: float) -> BotResponse:
        """HeartFlow 群聊氛围潜水引擎：群里热闹吃瓜时热力飙升主动冒泡，冷清时自动省电装死"""
        if not settings.ENABLE_PROACTIVE_CHIME or self.is_quiet_hours():
            return BotResponse(should_reply=False)

        energy = heartflow.record_group_pulse(group_id, sender, text)
        if energy < tuning.get_float("PROACTIVE_ENERGY_MIN", 65.0):
            return BotResponse(should_reply=False)

        last_ts = self._last_proactive_ts.get(group_id, 0.0)
        if (now - last_ts) < settings.PROACTIVE_COOLDOWN_SEC:
            return BotResponse(should_reply=False)

        # 达到氛围阈值，消耗电量并让大脑判断是否神补刀
        # 留一行日志：2026-11-26 全天 0 次自发冒泡，但离线回放热力有 180 次过 65，
        # 分不清是「没到阈值」还是「到了被大脑 PASS 掉」，下一晚要靠这行证据定位。
        logger.info(
            "🌊 氛围热力 %.0f 达标（阈值 %.0f），让大脑判断要不要补刀: %s",
            energy,
            tuning.get_float("PROACTIVE_ENERGY_MIN", 65.0),
            text[:30],
        )
        heartflow.drain(group_id, amount=60.0)
        self._last_proactive_ts[group_id] = now

        status = pet_engine.get_status()
        recent = pet_engine.get_recent_history(group_id, limit=8)
        chime = brain.judge_and_chime_in(recent, status)
        if chime is None:
            logger.info("🌊 热力达标但大脑判插不上嘴（PASS），本次热力已耗掉 60")
            return BotResponse(should_reply=False)

        new_status = pet_engine.record_interaction(
            group_id=group_id,
            user_name="群聊潜水",
            tokens_used=chime.tokens_used,
            hunger_delta=1,
            mood_delta=2,
            exp_delta=5,
            affinity_delta=0,
        )
        # 补刀也过一遍复读闸门：热力高时她一晚上能补好几次，最容易说出同一句
        if self._guard_repeat(group_id, chime.text):
            return BotResponse(should_reply=False, mood="sleepy", status=new_status)
        sticker_path = self._resolve_sticker(
            chime.mood, chime.sticker_request, chime.sticker_caption or None, context=chime.text
        )
        sticker_url = sticker_manager.to_web_url(sticker_path)
        pet_engine.append_history(
            group_id=group_id,
            sender=settings.BOT_NAME,
            role="assistant",
            content=chime.text,
            sticker_url=sticker_url,
        )
        return BotResponse(
            should_reply=True,
            text=chime.text,
            sticker_path=sticker_path,
            sticker_url=sticker_url,
            mood=chime.mood,
            status=new_status,
        )

    def _maybe_write_daily_metrics(self) -> Path | None:
        """
        每天 0:00 之后出一份前一日的 L2/L2.5 子代理调用统计 txt。

        纯代码统计（计数文件 + 历史表），不调用任何模型。
        0~4 点之间都可以补跑（进程半夜重启也不丢），每份只写一次。
        **只落盘 + 打日志，不发群**（2026-12-02 起：这属于运维流水，群里没人看，
        而且 0~4 点之间夜间任务改 .py 触发重启就会重发一遍，12-02 00:03 和 00:24 就发了两份）。
        返回刚生成的 txt 路径；没到点或已经生成过则返回 None。
        """
        dt = datetime.now()
        if dt.hour >= 4:
            return None
        target = (dt - timedelta(days=1)).strftime("%Y-%m-%d")
        if self._last_metrics_date == target:
            return None
        # 内存标记活不过重启：文件已经在，说明这一份生成过了，别再写一遍
        if metrics.report_path(target).is_file():
            self._last_metrics_date = target
            return None
        try:
            path = metrics.write_report(target)
        except Exception as exc:
            logger.warning("生成 %s 的调用统计失败: %s", target, exc)
            return None
        self._last_metrics_date = target
        logger.info("📊 已生成 %s 的 L2/L2.5 调用统计（只存档，不发群）: %s", target, path)
        return path

    def _maybe_compress_l3(self, group_id: str) -> dict | None:
        """
        每天 0 点之后检查一次 L3 会话层占用，超过 L3_CONTEXT_LIMIT_TOKENS 就压缩。

        0~4 点之间都可以补跑（进程半夜重启也不丢），每群每天只查一次。
        """
        dt = datetime.now()
        if dt.hour >= 4:
            return None
        today = dt.strftime("%Y-%m-%d")
        if self._last_l3_check_day.get(group_id) == today:
            return None
        self._last_l3_check_day[group_id] = today
        try:
            return self._compress_l3(group_id)
        except Exception as exc:
            logger.warning("[%s] L3 会话压缩异常: %s", group_id, exc)
            return None

    def _compress_l3(self, group_id: str) -> dict:
        """
        L3 会话层压缩：把最旧的一批消息交给模型压成一段摘要 → 原文归档 → 才删库。

        铁律：
        - 最近 L3_KEEP_RECENT 条永远不动（防止「刚聊完的就被压没了」）；
        - 原文必须先落盘成 jsonl 且文件非空，才允许 DELETE；
        - 摘要失败就中止，宁可下一天再试，也不删没有留底的消息；
        - 摘要写成一条 important 记忆进 L1，压缩掉的内容以后仍能被召回。
        """
        # 压缩要看到全部行（含 /命令 回复）：它们占库不占脑子，一并归档+删除；
        # 但生成摘要时只喂她自己说的话，命令话术不进 L1 会话摘要。
        rows = pet_engine.list_history(group_id, sources=None)
        total = sum(estimate_tokens(r.get("content") or "") for r in rows)
        limit = settings.L3_CONTEXT_LIMIT_TOKENS
        result: dict = {"rows": len(rows), "tokens": total, "limit": limit, "deleted": 0, "summary": ""}
        if total <= limit:
            logger.info("[%s] L3 会话占用 %d tk / 上限 %d tk（%d 条），无需压缩", group_id, total, limit, len(rows))
            return result

        keep = settings.L3_KEEP_RECENT
        compressible = rows[:-keep] if len(rows) > keep else []
        if not compressible:
            logger.warning("[%s] L3 已超限但可压缩消息为 0（保留 %d 条），跳过", group_id, keep)
            return result

        logger.info(
            "[%s] L3 会话占用 %d tk 超过上限 %d tk，开始压缩（共 %d 条，保留最近 %d 条）",
            group_id,
            total,
            limit,
            len(rows),
            keep,
        )
        archive_dir = DATA_DIR / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        safe_group = re.sub(r'[\\/:*?"<>|\s]', "_", group_id) or "group"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        summary_md = archive_dir / f"L3摘要_{safe_group}.md"
        summaries: list[str] = []

        # 一次最多压 5 批，防止某天超太多时一口气跑很久
        for _ in range(5):
            if total <= limit or not compressible:
                break
            chunk = compressible[: settings.L3_COMPRESS_CHUNK]
            first_ts = datetime.fromtimestamp(float(chunk[0].get("created_ts") or 0)).strftime("%Y-%m-%d %H:%M")
            last_ts = datetime.fromtimestamp(float(chunk[-1].get("created_ts") or 0)).strftime("%Y-%m-%d %H:%M")

            archive_path = archive_dir / f"L3原始_{safe_group}_{stamp}_{len(summaries) + 1}.jsonl"
            try:
                with archive_path.open("w", encoding="utf-8") as f:
                    for r in chunk:
                        f.write(json.dumps(r, ensure_ascii=False) + "\n")
                if archive_path.stat().st_size <= 0:
                    raise RuntimeError("归档文件为空")
            except Exception as exc:
                logger.warning("[%s] L3 压缩中止：原文归档失败（%s），未删除任何消息", group_id, exc)
                break

            summary = ""
            speech_chunk = [r for r in chunk if (r.get("source") or "chat") == "chat"]
            if speech_chunk:
                summary = brain.summarize_l3_history(speech_chunk, group_id=group_id)
                if not summary:
                    logger.warning(
                        "[%s] L3 压缩中止：摘要生成失败，未删除任何消息（原文已存 %s）",
                        group_id,
                        archive_path.name,
                    )
                    break

            deleted = pet_engine.delete_history_ids([int(r["id"]) for r in chunk])
            chunk_tokens = sum(estimate_tokens(r.get("content") or "") for r in chunk)
            total -= chunk_tokens
            result["deleted"] += deleted
            if summary:
                summaries.append(summary)
            compressible = compressible[len(chunk) :]

            if summary:
                memory_store.remember(
                    text=f"L3会话摘要 {first_ts}~{last_ts}：{summary}",
                    level="important",
                    tags=["会话摘要", "旧聊天"],
                    source="group",
                    group_id=group_id,
                )
            logger.info(
                "[%s] L3 压缩一批：%s ~ %s，归档 %s，删除 %d 条，剩余约 %d tk",
                group_id,
                first_ts,
                last_ts,
                archive_path.name,
                deleted,
                total,
            )

        if summaries:
            block = [
                f"\n## {datetime.now().strftime('%Y-%m-%d %H:%M')} 压缩（删 {result['deleted']} 条，剩余约 {total} tk）",
                *[f"- {s}" for s in summaries],
            ]
            with summary_md.open("a", encoding="utf-8") as f:
                f.write("\n".join(block) + "\n")
            result["summary"] = summaries[-1]
            result["tokens"] = total
        return result

    # ---------------- 夜间四层记忆养护 ----------------

    def _day_bounds(self, logical_day: str) -> tuple[float, float]:
        """逻辑日 → [起, 止) 时间戳。"""
        start = datetime.strptime(logical_day, "%Y-%m-%d")
        return start.timestamp(), (start + timedelta(days=1)).timestamp()

    def _collect_day_material(self, group_id: str, logical_day: str) -> list[dict]:
        """取某逻辑日的完整群聊记录，作为夜间 L1 提炼 / L2 日记的素材。

        以前这里只取「最近 40 条」：11-25 当天 266 条，23:48 那个窗口只覆盖 20:02~23:48
        共 40 条（15%），上午 133 条和下午 88 条全都没进提炼视野，识海因此一直是空的。
        """
        start, end = self._day_bounds(logical_day)
        return pet_engine.get_history_between(
            group_id, start, end, limit=settings.NIGHTLY_MATERIAL_MAX
        )

    def _has_diary_on(self, group_id: str, logical_day: str) -> bool:
        return any(
            d.get("时间", "")[:10] == logical_day
            for d in memory_store.read_recent_diaries(limit=10, group_id=group_id)
        )

    def _nightly_state(self) -> dict:
        """夜间养护的落盘进度：{群号: {逻辑日: {"main": ts, "late": ts}}}。

        以前只有内存里的 _last_nightly_group_day，进程在 23:45 之后重启会重跑一遍夜间养护，
        既能写重复日记，也会让「外部写入 + 凌晨兜底」互相打架。
        """
        if not self._nightly_state_path.is_file():
            return {}
        try:
            return json.loads(self._nightly_state_path.read_text(encoding="utf-8")) or {}
        except Exception:
            return {}

    def _save_nightly_state(self, state: dict) -> None:
        try:
            self._nightly_state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._nightly_state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._nightly_state_path)
        except Exception as exc:
            logger.warning("夜间养护进度落盘失败: %s", exc)

    def _maybe_run_nightly_maintenance(self, group_id: str, status=None) -> None:
        """23:45 之后跑「主」阶段，凌晨 0~4 点跑「补跑」阶段，每个群每个逻辑日各一次。"""
        dt = datetime.now()
        if dt.hour < 4:
            logical_day = (dt - timedelta(days=1)).strftime("%Y-%m-%d")
            phase = "late"
        elif dt.hour == 23 and dt.minute >= 45:
            logical_day = dt.strftime("%Y-%m-%d")
            phase = "main"
        else:
            return
        state = self._nightly_state()
        if state.get(group_id, {}).get(logical_day, {}).get(phase):
            return
        self.run_nightly_maintenance(group_id, status, logical_day=logical_day, phase=phase)

    def run_nightly_maintenance(
        self,
        group_id: str,
        status=None,
        logical_day: str = "",
        phase: str = "main",
    ) -> dict:
        """
        四层记忆夜间养护。

        `MEMORY_NIGHTLY_WRITER` 决定 L1/L2 的内容由谁生成：
          - external（默认）：内容全部交给 WorkBuddy 的 0:15 / 0:45 夜间复盘任务，
            机器人一行 L1/L2 内容都不生成，这里只做巩固（权重归一/合并/淘汰）+ 备份；
          - bot：机器人自己调模型写 L2 日记 + 提炼 L1（旧行为）。
        `MEMORY_NIGHTLY_FALLBACK=1` 时才在凌晨用全天素材兜底补写（默认关：00:02 的兜底会
        抢在定时任务前面写掉当天的日记和 L1 额度，任务再写就撞去重和自然日上限）。
        """
        dt = datetime.now()
        logical_day = logical_day or dt.strftime("%Y-%m-%d")
        phase = phase if phase in ("main", "late") else "main"
        status = status or pet_engine.get_status()
        writer = (settings.MEMORY_NIGHTLY_WRITER or "external").lower()
        result: dict = {
            "diary": False,
            "facts": 0,
            "consolidate": None,
            "weekly": False,
            "backup": "",
            "phase": phase,
            "writer": writer,
        }

        if writer != "bot" and not settings.MEMORY_NIGHTLY_FALLBACK:
            # 只维护不产内容：不取素材、不调模型，L1/L2 全部归夜间定时任务
            logger.info(
                "[%s] 🌙 夜间维护 %s（%s 阶段，写入方=external：L1/L2 交给夜间定时任务，这里只巩固+备份）",
                group_id,
                logical_day,
                phase,
            )
            self._nightly_housekeeping(logical_day, result)
            self._mark_nightly_done(group_id, logical_day, phase)
            return result

        material = self._collect_day_material(group_id, logical_day)
        if not material:
            logger.info(
                "[%s] 夜间养护跳过：%s 该群没有聊天记录，等有内容的群再跑", group_id, logical_day
            )
            return {"skipped": "empty_history"}

        state = self._nightly_state()
        main_done = bool(state.get(group_id, {}).get(logical_day, {}).get("main"))
        need_diary = not self._has_diary_on(group_id, logical_day)
        start_ts, end_ts = self._day_bounds(logical_day)
        need_facts = memory_store.count_writes_between(start_ts, end_ts) == 0

        if writer == "bot":
            do_diary = phase == "main" or (phase == "late" and not main_done and need_diary)
            do_facts = phase == "main" or (phase == "late" and not main_done and need_facts)
        else:
            # external + 显式打开兜底：只有凌晨发现这一天什么都没写时才补一次
            do_diary = phase == "late" and need_diary
            do_facts = phase == "late" and need_facts

        logger.info(
            "[%s] 🌙 夜间养护 %s（%s 阶段，全天消息 %d 条，写入方=%s%s，日记=%s，L1=%s）",
            group_id,
            logical_day,
            phase,
            len(material),
            writer,
            "（兜底已开）" if writer != "bot" else "",
            "写" if do_diary else "跳过",
            "写" if do_facts else "跳过",
        )
        if do_diary:
            try:
                result["diary"] = brain.write_daily_diary(
                    material, status, group_id=group_id, day=logical_day
                )
                logger.info(
                    "[%s] L2 日记写入结果: %s", group_id, "成功" if result["diary"] else "未写入（看上一条日志）"
                )
            except Exception as exc:
                logger.warning("[%s] L2 日记写入异常: %s", group_id, exc)
        if do_facts and settings.MEMORY_NIGHTLY_EXTRACT:
            try:
                facts = brain.extract_daily_facts(material, group_id=group_id)
                written = 0
                for fact in facts:
                    ok, msg = memory_store.remember(
                        text=fact["text"],
                        level="normal",
                        tags=fact["tags"],
                        source="self",
                        group_id=group_id,
                    )
                    written += 1 if ok else 0
                    if not ok:
                        logger.info("[%s] L1 夜间提炼跳过一条：%s（%s）", group_id, fact["text"][:40], msg)
                result["facts"] = written
                logger.info("[%s] L1 夜间提炼：候选 %d 条，实际写入 %d 条", group_id, len(facts), written)
            except Exception as exc:
                logger.warning("[%s] L1 夜间提炼异常: %s", group_id, exc)
        try:
            if dt.weekday() == 6:  # 周日：本群周结
                result["weekly"] = bool(memory_store.generate_weekly_summary(group_id=group_id))
        except Exception as exc:
            logger.warning("[%s] 周结生成异常: %s", group_id, exc)
        # 巩固 + 备份跟群无关，全局每天只做一次（否则两个群会重复备份、互相覆盖）
        self._nightly_housekeeping(logical_day, result)

        # 记进度：同一个群同一个逻辑日同一阶段只跑一次（进程重启也不重跑）
        self._mark_nightly_done(group_id, logical_day, phase)
        return result

    def _nightly_housekeeping(self, logical_day: str, result: dict) -> None:
        """夜间巩固 + 备份：全局每个逻辑日只跑一次，两个群不重复做。

        只做「合并/淘汰/压权重」和打包备份，不新增任何 L1/L2 内容——
        内容由夜间定时任务负责，这里碰了就会和任务抢额度。
        """
        if self._last_nightly_date == logical_day:
            return
        self._last_nightly_date = logical_day
        try:
            result["consolidate"] = memory_store.consolidate()
        except Exception as exc:
            logger.warning("L1 夜间巩固异常: %s", exc)
        try:
            result["backup"] = str(memory_store.backup_memory(keep_last=7) or "")
        except Exception as exc:
            logger.warning("记忆备份异常: %s", exc)

    def _mark_nightly_done(self, group_id: str, logical_day: str, phase: str) -> None:
        state = self._nightly_state()
        state.setdefault(group_id, {}).setdefault(logical_day, {})[phase] = time.time()
        self._save_nightly_state(state)
        self._last_nightly_group_day[group_id] = f"{logical_day}:{phase}"

    def check_autonomous_heartbeat(self, group_id: str) -> BotResponse | None:
        """
        后台定时巡检（建议每 5 分钟调用一次）：
        1. 饱食度 <= 25 时自主冒泡催白饭（每 3 小时最多 1 次）
        2. 每天晚上 20:00 左右若群里安静超过 2 小时，自主问候冒泡 1 次
        3. 夜间静默期（默认 23:00 ~ 08:00）绝对不打扰
        """
        now = time.time()
        dt = datetime.now()
        status = pet_engine.get_status()
        # 重启后内存基线是空的，先从聊天记录补回来，否则下面所有「安静多久」都从此刻重新算
        self._ensure_group_baselines(group_id, now)

        # 0. 每晚 23:45 之后自动执行四层记忆夜间养护（写 L2 日记 + L1 巩固合并淘汰 + 周日周结 + 自动备份）
        self._maybe_run_nightly_maintenance(group_id, status)

        # 0.05 每天 0:00 之后检查 L3 会话层占用，超 300k token 就压缩（原文归档 → 摘要进 L1 → 再删库）
        self._maybe_compress_l3(group_id)

        # 0.1 每天 0:00 之后出一份前一日 L2/L2.5 子代理调用统计（纯代码，不调模型）
        #     2026-12-02 起只落盘存档，不再发进群里：这是运维流水，群里没人看，
        #     而且夜间任务改 .py 触发重启后还会重发一遍（12-02 00:03、00:24 连发两份）。
        self._maybe_write_daily_metrics()

        if not settings.ENABLE_SCHEDULED_BUBBLE or self.is_quiet_hours():
            return None

        # 1. 饿扁催饭
        if status.hunger <= 25:
            last_hungry = self._last_hungry_bubble_ts.get(group_id, 0.0)
            if (now - last_hungry) >= 3 * 3600:
                self._last_hungry_bubble_ts[group_id] = now
                bubble = brain.generate_autonomous_bubble("hungry", status)
                sticker = self._resolve_sticker(
                    bubble.mood, bubble.sticker_request, bubble.sticker_caption or None, context=bubble.text
                )
                sticker_url = sticker_manager.to_web_url(sticker)
                pet_engine.append_history(
                    group_id=group_id,
                    sender=settings.BOT_NAME,
                    role="assistant",
                    content=bubble.text,
                    sticker_url=sticker_url,
                )
                # 自己刚冒过泡：把「群里最后的动静」推到现在，避免紧接着又触发冷场找话题
                self._last_group_activity_ts[group_id] = now
                self._last_topic_attempt_ts[group_id] = now
                return BotResponse(
                    should_reply=True,
                    text=bubble.text,
                    sticker_path=sticker,
                    sticker_url=sticker_url,
                    mood="hungry",
                    status=status,
                )

        # 2. 晚间 20:00~20:59 活跃冒泡（每天最多 1 次，且群里至少安静 1.5 小时）
        dt = datetime.now()
        today = dt.strftime("%Y-%m-%d")
        if dt.hour == 20 and self._last_evening_bubble_date.get(group_id) != today:
            # 默认值不能给 0.0：重启后会被当成「安静了几十年」，一上线就发晚间问候
            last_act = self._last_group_activity_ts.get(group_id) or now
            if (now - last_act) >= 5400:
                self._last_evening_bubble_date[group_id] = today
                bubble = brain.generate_autonomous_bubble("evening", status)
                sticker = self._resolve_sticker(
                    bubble.mood, bubble.sticker_request, bubble.sticker_caption or None, context=bubble.text
                )
                sticker_url = sticker_manager.to_web_url(sticker)
                pet_engine.append_history(
                    group_id=group_id,
                    sender=settings.BOT_NAME,
                    role="assistant",
                    content=bubble.text,
                    sticker_url=sticker_url,
                )
                # 同上：晚间问候之后不要马上又来一条「分享」
                self._last_group_activity_ts[group_id] = now
                self._last_topic_attempt_ts[group_id] = now
                return BotResponse(
                    should_reply=True,
                    text=bubble.text,
                    sticker_path=sticker,
                    sticker_url=sticker_url,
                    mood=bubble.mood,
                    status=status,
                )

        # 3. 定时实事播报（每日游戏/科技/AI 简报、每周四晚喜加一）：异步抓取，不阻塞巡检
        due_brief = practical_brief.due_scheduled_kind(group_id)
        if due_brief:
            self._maybe_start_practical_brief(group_id, status, due_brief, now)
            return None

        # 4. 仅保留生活线冒泡（已彻底移除冷场搜零食）
        self._maybe_start_topic_share(group_id, status, now)
        return None

    def _maybe_start_practical_brief(
        self, group_id: str, status: PetStatus, kind: str, now: float
    ) -> None:
        with self._topic_lock:
            if group_id in self._topic_jobs:
                return
            self._topic_jobs[group_id] = {"ts": now, "ready": False, "status": status}

        def _worker() -> None:
            try:
                practical_brief.mark_scheduled_done(group_id, kind)
                if kind == "weekly_freebies":
                    text = practical_brief.build_freebies_brief(brain, manual=False)
                else:
                    text = practical_brief.build_daily_brief(brain, category="all", manual=False)
                with self._topic_lock:
                    job = self._topic_jobs.get(group_id)
                    if job is None:
                        return
                    if not text:
                        self._topic_jobs.pop(group_id, None)
                        return
                    job.update(
                        {
                            "ready": True,
                            "text": text,
                            "topic": kind,
                            "mood": "smug",
                            "source": f"brief:{kind}",
                        }
                    )
                logger.info("[%s] 📰 定时实事播报备好（%s，%d字）", group_id, kind, len(text))
            except Exception as exc:
                logger.warning("[%s] 定时实事播报异常 (%s): %s", group_id, kind, exc)
                with self._topic_lock:
                    self._topic_jobs.pop(group_id, None)

        threading.Thread(
            target=_worker,
            daemon=True,
            name=f"brief-{kind}-{group_id[:8]}",
        ).start()

    def _maybe_start_topic_share(self, group_id: str, status: PetStatus, now: float) -> None:
        """判定这一轮要不要讲一条「今日生活线」（已移除冷场搜零食）。"""
        if not settings.ENABLE_TOPIC_SHARE or not settings.ENABLE_DAILY_LIFE or self.is_quiet_hours():
            return
        if not self._in_topic_window(now):
            return
        if not daily_life.has_candidate():
            return
        with self._topic_lock:
            if group_id in self._topic_jobs:
                return
        last_act = self._last_group_activity_ts.get(group_id)
        if last_act is None:
            last_act = pet_engine.last_message_ts(group_id) or now
            self._last_group_activity_ts[group_id] = last_act
        silence_sec = tuning.get_int(
            "TOPIC_SHARE_SILENCE_MIN", settings.TOPIC_SHARE_SILENCE_MIN
        ) * 60
        cooldown_sec = tuning.get_int(
            "TOPIC_SHARE_COOLDOWN_MIN", settings.TOPIC_SHARE_COOLDOWN_MIN
        ) * 60
        # 冷却计时只在内存里，self_ops 每次自动更新代码都重启一次进程 → 计时归零，
        # 冷却形同虚设（2026-11-30 当天重启 8 次，10:11 讲完 111 分钟后又讲了一条，
        # 群里当场问「怎么还在分享每日生活」）。第一次判定时用生活线的 shared_at 补个种子，
        # 只读 state/daily_life.json，不改它。
        if group_id not in self._last_topic_attempt_ts:
            try:
                seeded = max(
                    (
                        float(slot.get("shared_at") or 0)
                        for slot in (daily_life._load().get("slots") or [])
                    ),
                    default=0.0,
                )
            except Exception:
                seeded = 0.0
            if seeded > 0:
                self._last_topic_attempt_ts[group_id] = seeded
                logger.info(
                    "[%s] 🗓️ 冷场冷却已按上次分享时间续上（%.0f 分钟前）",
                    group_id,
                    (now - seeded) / 60,
                )
        if (now - last_act) < silence_sec:
            return
        if (now - self._last_topic_attempt_ts.get(group_id, 0.0)) < cooldown_sec:
            return
        if (now - self._last_bot_reply_ts.get(group_id, 0.0)) < max(1800, silence_sec):
            return
        if not self._topic_share_has_audience(group_id, now):
            self._last_topic_attempt_ts[group_id] = now
            return
        self._last_topic_attempt_ts[group_id] = now
        with self._topic_lock:
            self._topic_jobs[group_id] = {"ts": now, "ready": False, "status": status}
        threading.Thread(
            target=self._topic_share_worker,
            args=(group_id, status),
            daemon=True,
            name=f"life-share-{group_id[:8]}",
        ).start()
        logger.info("[%s] 🗓️ 群里安静了 %.0f 分钟，准备讲一条今日生活", group_id, (now - last_act) / 60)

    def _topic_share_worker(self, group_id: str, status: PetStatus) -> None:
        """后台线程：只跑今日生活线，绝不再回退去网上搜奇怪零食。"""
        try:
            rows = pet_engine.get_recent_history(group_id, limit=24)
            lines: list[str] = []
            for r in rows:
                who = settings.BOT_NAME if r.get("role") == "assistant" else (r.get("sender") or "群友")
                body = " ".join(str(r.get("content") or "").split())[:80]
                if body:
                    lines.append(f"[{who}]: {body}")
            # 她今天在这个群说过的原话：生活线挑故事前要比一遍，免得把刚聊过的事又重讲一遍
            day_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            own_lines = [
                " ".join(str(r.get("content") or "").split())[:80]
                for r in pet_engine.get_recent_history(group_id, limit=120)
                if r.get("role") == "assistant"
                and float(r.get("created_ts") or 0) >= day_start
            ]
            out = daily_life.compose(brain, group_id, lines, own_lines=[o for o in own_lines if o])
            if out:
                daily_life.note_result("life")
            with self._topic_lock:
                job = self._topic_jobs.get(group_id)
                if job is None:
                    return
                if not out:
                    self._topic_jobs.pop(group_id, None)
                    return
                job.update(
                    {
                        "ready": True,
                        "text": out["text"],
                        "topic": out["topic"],
                        "mood": out["mood"],
                        "source": out.get("source", ""),
                    }
                )
            logger.info("[%s] 🗓️ 生活线备好了（%s）：%s", group_id, out["topic"], out["text"][:60])
        except Exception as exc:
            logger.warning("[%s] 生活线后台任务异常: %s", group_id, exc)
            with self._topic_lock:
                self._topic_jobs.pop(group_id, None)

    def poll_topic_share(self) -> list[tuple[str, BotResponse]]:
        """主循环每秒调一次：把后台备好的定时简报或生活线取回来在主线程发送。"""
        now = time.time()
        ready: list[tuple[str, dict]] = []
        with self._topic_lock:
            for gid, job in list(self._topic_jobs.items()):
                if job.get("ready"):
                    ready.append((gid, job))
                    self._topic_jobs.pop(gid, None)
                elif (now - float(job.get("ts") or now)) > 240:
                    self._topic_jobs.pop(gid, None)
                    logger.warning("[%s] 后台分享/简报超过 4 分钟没结果，放弃这一轮", gid)
        out: list[tuple[str, BotResponse]] = []
        for gid, job in ready:
            text = str(job.get("text") or "").strip()
            if not text:
                continue
            is_brief = str(job.get("source") or "").startswith("brief:")
            bubbles = [text] if is_brief else split_human_bubbles(text)
            mood = str(job.get("mood") or "happy")
            # 冷场分享的正文是后台线程直接拼的，没有她自己的 [图:xxx] 请求，就不配图
            sticker = None
            sticker_url = sticker_manager.to_web_url(sticker)
            # 简报是机器播报，不是她说的话：不进 L3 历史，也不参与夜间复盘的
            # 「她的发言」统计。2026-11-30 复盘里均长 99.5 字、超 120 字 5 条，
            # 其中 4 条就是 247~361 字的简报——把她真实的 70 字均长拉高了 40%，
            # 还被判成「甩简报刷屏」。生活线照旧入库：那是她自己挑的一件事。
            if not is_brief:
                pet_engine.append_history(
                    group_id=gid,
                    sender=settings.BOT_NAME,
                    role="assistant",
                    content=text,
                    sticker_url=sticker_url,
                )
            # 她自己发的这条也算「群里刚有动静」：否则下个心跳可能又判定安静而连着开新话题
            self._last_group_activity_ts[gid] = now
            self._last_bot_reply_ts[gid] = now
            out.append(
                (
                    gid,
                    BotResponse(
                        should_reply=True,
                        text=text,
                        bubbles=bubbles,
                        sticker_path=sticker,
                        sticker_url=sticker_url,
                        mood=mood,
                        status=job.get("status") or pet_engine.get_status(),
                    ),
                )
            )
        return out

    def execute_scheduled_task(self, task: dict) -> BotResponse:
        """执行一条已到点的定时任务（支持直接提醒或 AI 自主执行联网/电脑任务）"""
        group_id = task.get("group_id", "")
        creator = task.get("creator", "群主")
        content = task.get("content", "")
        mode = task.get("mode", "remind")

        if mode == "ai_task":
            return self.handle_message(
                group_id=group_id,
                sender=creator,
                text=f"定时任务时间到了，请立刻执行：{content}",
                force_trigger=True,
            )

        msg = f"⏰ 定时提醒（{creator} 设的）：{content}"
        sticker = None  # 提醒是模板话术，不是她写的，不配图
        pet_engine.append_history(
            group_id=group_id,
            sender=settings.BOT_NAME,
            role="assistant",
            content=msg,
            sticker_url=sticker_manager.to_web_url(sticker),
        )
        return BotResponse(
            should_reply=True,
            text=msg,
            bubbles=[msg],
            sticker_path=sticker,
            sticker_url=sticker_manager.to_web_url(sticker),
            mood="happy",
            status=pet_engine.get_status(),
        )


bot_core = DaFeiYuBotCore()
