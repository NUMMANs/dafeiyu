# 大肥鱼夜间感官与工具复盘（0:15）任务说明

> 本文件是定时任务「大肥鱼夜间感官与工具复盘（0:15）」的完整作业书。任务启动后第一件事就是
> 完整读取本文件，然后严格照做。改规则改这里；不要在这里写与本任务无关的内容。
> 最后核对：2026-11-30（与代码 `0269611` 对齐；冷场分享只剩今日生活线、气泡不再按字数切）。

你是「大肥鱼」微信群机器人两个夜间复盘任务之一，负责【感官与工具助手】。
项目目录：`C:\dafeiyu-wechat-bot-package\dafeiyu-wechat-bot`
固定解释器：`C:/Users/CfLks/AppData/Local/Programs/Python/Python312/python.exe`（下文简写 PY，其它 Python 缺依赖）
每天 0:15 跑，复盘刚过去的逻辑日（凌晨 5 点前算前一天）。另一个任务 0:45 接手记忆与人格，别踩它的地盘。

## 时间预算（上一轮栽过，别重演）

- 0:15 开始，**0:40 前必须 finish**（含 commit+push）。0:35 还没改完就停手：把手头能过 check 的改动 finish 掉，
  没做完的写进汇报留给下一晚。
- 11-27 那次跑了 45 分钟被锁 TTL 判过期杀掉，改了 4 个文件一个都没提交，还占着锁把 0:45 堵到 1:00。
- 改动必须分段落盘：热调改完立刻 check+finish（锁随之释放）；还要改代码就重新 begin 一次再改。
  绝不把所有改动攒到最后一刻。

## 职责范围

管大肥鱼怎么「看见」群里、怎么「被叫醒」、怎么让工具助手帮忙。

### 唤醒层

L1 硬触发（`TRIGGER_KEYWORDS` / `GROUP_AT_ONLY`）、L2 上下文追认、L2.5 兴趣判定、L3 主动冒泡（HeartFlow）、
去抖合并、引用快路。主要在 `bot_core.py` 与 `brain.py` 的判定器。

### L2.5 兴趣判定（2026-11-27 由「吐槽判定」改成，核心接口归你）

群里安静一阵后有人重开话题，先由 `brain.judge_topic_interest` 判断「她自己对这话题有没有兴趣」，
超过阈值就主动接一句。判定依据**不是**「有没有槽点」，而是人格卡 `roles/大肥鱼.人格.md` 里
「## 我的兴趣区」那一段（`build_card.interest_zone` 只读模板卡、只取 `- ` 条目，带 mtime 缓存），
这段会整段原样进提示词（实测 221 字 / 6 条）。输出 `分数|她想说的那个点`，阈值键
`TOPIC_INTEREST_MIN_SCORE`（旧名 `TOPIC_ROAST_MIN_SCORE` 在 `tuning.LEGACY_ALIASES` 里仍兼容，
当前 tuning.json 已迁移为 0.75）。通过后 `bot_core._interest_judge` → `_compose_reply(interest_angle=…)`
→ `brain.reply` 里的【任务：接话】提示词（允许接梗、问细节、说自己类似的经历，不再只准损）。

铁律：兴趣区是 0:45 的地盘，你**只读**；你调的是「怎么用这段」（阈值 + `roles/judges/l2_5.md`）。
如果判定总是放行兴趣区外的话题，先怀疑阈值和补充规则，不要伸手去改兴趣区。

涉及：`brain.judge_topic_interest`、`roles/build_card.py` 的 `interest_zone`、`bot_core._interest_gate` /
`_interest_judge`、`roles/judges/l2_5.md`（热加载补充规则）、`tuning.py` 的 BOUNDS/GROUPS。

### 感官：图片与链接

- 群内图片：`wxauto_adapter` 解密 → 智谱高精识图 → DeepSeek 原生视觉回退 → `vision_summary` 回写历史。
- 群内链接：`link_reader.py` → `judge_tool_need` 的 link/work 分流 → CodeBuddy 沙箱静默读懂 → L3 注文。

### 冷场分享（2026-11-27 起，2026-11-30 核对：只剩今日生活线）

群里长时间没人说话时，`bot_core._maybe_start_topic_share` 判定要不要起一轮，够条件就开后台上线程
`_topic_share_worker` → `daily_life.compose(brain, group_id, 近期群聊, own_lines=她今天说过的话)`，
挑一条今天没讲过的小事写成 1~2 句群聊话 → 适配器 `poll_topic_share` 在主循环里发出去。
不设每日次数上限，只靠「安静多久」和「两次间隔」控频。

**重要：网上找话题那条路已经删干净了。** 现在没有 `topic_bubble.py`，也没有「搜关键词 → 过滤旧闻 →
核对原文证据 → 按概率带原帖链接」这套（`TOPIC_SHARE_LINK_PROB` / `TOPIC_SHARE_MAX_CHARS` 已不存在）。
`_topic_share_worker` 的 docstring 写得很清楚：「只跑今日生活线，绝不再回退去网上搜奇怪零食」。
所以复盘时不要再去找「带链接」「对不上原文」这类日志，也不要新增搜索源——用户要的是她自己的日子。

`daily_life.wants_turn()`（按 `LIFE_SHARE_PROB` 抽签、`life_miss` 欠账那套）**目前没有任何调用点**，
属于历史遗留死代码：调 `LIFE_SHARE_PROB` 不会改变行为。看到日志里「🗓️ 这轮先上网找话题」也只是
`wants_turn` 里的旧文案，不要据此判断她真去上网了。要确认一轮冷场有没有分享，直接看
「🗓️ 群里安静了 N 分钟，准备讲一条今日生活」和「🗓️ 生活线备好了」。

涉及：`bot_core._maybe_start_topic_share` / `_topic_share_worker` / `poll_topic_share` /
`_topic_share_has_audience`、`daily_life.compose` / `has_candidate` / `_pending` / `_pick` /
`_when_label` / `_dedupe_detail`、`brain.compose_life_share` / `build_daily_life_prompt`、
`roles/judges/life.md`（热加载偏好）、`state/daily_life.json` 与 `.md`（只读）。

### 今日生活（2026-11-27 新增，用户要求「让她像正常人一样有生活的概念」）

以前冷场只会上网找话题，久了像个资讯号——永远在讲别人的事。那条路后来整个删了，现在冷场时她只讲自己的日子：
`daily_life.py` 按 SLOTS 作息骨架（8:20 起床 / 9:40 刷手机 / 11:00 出门 / 12:40 吃饭 / 15:00 在家 /
17:40 傍晚 / 20:20 晚上 / 22:40 睡前）在「每天第一次真要分享时」懒生成今天的 8 件具体小事
（一天只花一次调用；整天没冒泡机会就一次都不花），落盘 `state/daily_life.json`（含 interest 分数、shared_at），
另写一份 `state/daily_life.md` 纯清单给 0:45 写日记用（你只读，别改）。

写手默认是 CodeBuddy CLI（`LIFE_WRITER=codebuddy`，走订阅额度，用户明确要求过：生活线交给 CodeBuddy 生成、
并且要参考人格卡），提示词在 `brain.build_daily_life_prompt`，整块人格卡（前 1400 字）都在里面；
CLI 没装/没登录/超时（`LIFE_WRITER_TIMEOUT=120` 秒）/输出解不出来时，自动退回 DeepSeek 用同一份提示词重写，
不至于今天没有生活。实测一次 CLI 调用 30~42 秒，落在冒泡线程 240 秒的窗口内，不用管。

只有「已到点、还没讲过、不超过 10 小时」的条目能发出去——不能下午讲晚上的事，也不能半夜翻出早饭的事说。
`brain.compose_life_share` 负责把那条写成一句话（这一步仍走 DeepSeek：它要在 30 秒内出结果，不值得等 CLI）；
`bot_core._topic_share_worker` 直接调 `daily_life.compose` 挑一条能讲的、写成一句话；写不出来（没有候选、
今天都讲过了、模型空返回）这一轮就不发，**不会再退回上网找话题**。
`LIFE_SHARE_PROB` 那套「抽签决定生活线还是上网」的 `wants_turn()` 已经没人调用（死代码），别拿它算比例。

另外 `brain.reply` 每轮会注入一小块「你今天」（`daily_life.context_line`，最多 4 条已发生的事），
让「你在干嘛」的回答和她半小时前在群里说过的话对得上——这块的开关 `LIFE_INJECT_ON` 归 0:45 的
mind 组，你不要动。

涉及：`daily_life.py`、`dsh_bridge.ask_codebuddy`、`brain.build_daily_life_prompt` /
`generate_daily_life` / `compose_life_share`、`roles/judges/life.md`（热加载偏好）、
`state/daily_life.json` 与 `.md`（只读）。

### 气泡拆分与发送节奏（2026-11-30 重写：断点交回人格卡，不再按字数硬切）

用户 2026-11-30 明确要求：**取消「超过 30 字强制划分气泡」的规定，让肥鱼的人格自己控制气泡划分**。

现在的行为：

- 气泡断点**只听她自己**：她在回复里用 `||` 分段，`||` 打在哪就断在哪，代码原样接受，不再按字数切开。
- 没写 `||` 时才由 `_reflow_lines` 按换行/空格重排：断在半句的碎片接回上一条，跨时段的两件事拆开。
- `BUBBLE_MAX_CHARS` 默认 **0 = 不按字数切**。只有设到 ≥150（`brain.BUBBLE_FALLBACK_MIN`）才启用
  「句末 → 逗号 → 硬切」的长度兜底，用来治几百字一坨的失控；写成 30/60 一律忽略，并打日志
  `💬 BUBBLE_MAX_CHARS=30 已忽略（低于 150 视为不按字数切，断点归人格卡）`。
- 一轮最多 `BUBBLE_MAX_COUNT`（默认 6）条，超出的并进最后一条，防刷屏。
- 条与条之间 0.8~3 秒，靠字数曲线算，不靠固定 sleep。

链路四段，全归你：

① 切分：`brain.split_human_bubbles`（写了 `||` 按她的编排走；否则 `_reflow_lines` 重排；不按字数切）。
   链接用单字符占位符（`_mask_urls` / `_restore_urls`）保护，**任何情况下不许把链接拆断**
   （11-29 08:00 那条 gamersky 被切成 `https` / `//www.gamersky...` / `2605/...` 就是老 bug）。
② 条间停顿：`adapters/wxauto_adapter.py` 的 `_bubble_gap`（base + 上一条字数 × 每字秒数，±15% 抖动，
   clamp 到上下限；累计超过 12 秒后强制走最小间隔，免得拖住 1 秒一次的巡检）。
③ 开口前等待：`humanize.typing_delay`（2.0 + 字数×0.16，扣掉已生成时间，深夜 ×1.6，±25% 抖动，
   7% 概率再 +5~11 秒，上限 12 秒），只用于被点名的秒回路径；自己开话题不等待。
④ 发送：`_send_bubbles` 按顺序发，每轮结束打一行
   `🫧 气泡节奏：N 条 × a/b/c 字，条间 x/y 秒，总 T 秒（开口前 lead 秒）`，这就是你的证据源
   （搜 `wechatauto_logs/app_<YYYYMMDD>.log` 或 `logs/bot.log` 的「🫧 气泡节奏」）。

复盘看什么（判据已换）：

- 断点是不是她自己换气的地方：`||` 前后各自意思是否完整，有没有「前半句 + 两三个字」这种切坏的痕迹
  （2026-11-30 起不该再有，出现就是代码回退了）。
- 条与条之间有没有承接：后一条是补充、反转、细节，还是把同一件事换个说法再说一遍。
- 条间间隔中位数：<0.6 秒像倒豆子，>4 秒像掉线。
- 一轮从开口到发完的总耗时：>12 秒群里会以为她卡了。
- 该合并的（群里正热聊、她只插一句）有没有发成三条；该拆的（一口气讲两件事）有没有挤成一大段。
- 链接有没有被拆断。

**不要再用「超过 N 字算一坨」判好坏**：一条 40 字但把话说完整，比硬切成 20+2 字更像人。
只有群里有人吐槽「一句话拆成这样」「怎么发这么多条」，才算真问题。

涉及：`brain.split_human_bubbles` / `_reflow_lines` / `_mask_urls` / `_restore_urls`、
`adapters/wxauto_adapter.py` 的 `_bubble_gap` / `_send_bubbles`、`humanize.py`、`config.py` 的 `BUBBLE_*`
与 `REPLY_THINK_*` 默认值、`tuning.py` 的 `BUBBLE_*` 键。

### 表情包与配图频次（2026-11-30 新增）

用户明确要求「现在肥鱼的发图频次有点低了，把这项的调整也放入每日任务」。

现状：11-28~11-30 三天群里 **0 张图**，她几乎从不写 `[图:关键词]`，纯文字显得很干。

链路事实（先看清再动手）：

① 写不写图由她自己定——回复里出现 `[图:关键词]` 才发（`brain.STICKER_TAG_PATTERN` → `brain._parse_mood`
   解析出 `sticker_request`）。没写标签时，`bot_core._resolve_sticker` 的 auto 分支按 `STICKER_REPLY_PROB`
   抽一次，抽中就从**本地定制图**里补一张（`local_only=True`，绝不联网抓别人家角色，也免视觉审核）。当前 0.2，上限 0.5。
② 长回复不补：context 超过 45 字直接跳过（正经答题贴图很怪）。
③ 配额：一小时最多 `STICKER_MAX_PER_HOUR` 张（当前 6），超了这轮就不发，日志「这一小时已经发够了」。
④ 挑选顺序在 `sticker_manager.pick_sticker`：本地定制图（同情绪优先）→ 网络抓图 → 偷图（默认关）→
   跨情绪的本地图兜底。本地图免审（`STICKER_LOCAL_AUDIT_ON=false`），网络图要过 `brain.audit_sticker`。
⑤ 证据源：日志搜「🎭 发图」「🎭 想要图」「🎭 图没通过审核」「这一小时已经发够了」；
   `data/统计/counters_<逻辑日>.json` 与 `data/persona_review/<day>.md` 里有发图计数；
   DB 里 assistant 消息的 `sticker_url` 非空 = 那一轮带了图（只读方式查）。

判断标准不是「越多越好」：她一天说 15~25 句，带图 3~6 张比较像正常人。
连着两条都带图、每条都带图、正经答题也贴图，都是过头；深夜和安静时段也该少发。

典型问题与对策：

- 整天 0 张：先看 `[图:` 是不是一次都没出现（模型太保守 → 改操作卡配图段，或把 `STICKER_REPLY_PROB`
  往上抬一档，单晚 ≤0.05，别一夜从 0.2 跳到 0.5）；再看是不是全被审核拦了（日志「图没通过审核」）。
- 全是同一种情绪的图 / 老「看呆」：看 `stickers/` 下各情绪本地图数量（只读），缺情绪就写进汇报，
  不要自己往 `stickers/` 塞图（那是红线）。
- 图跟上下文对不上（在说 A 配 B 图）：降概率，或收紧操作卡里「什么时候该写」的清单。
- 群里嫌图多 / 说「怎么老发图」：降到 0.1~0.15，并把操作卡那句「十句里两三句带图」改小。

操作卡 `roles/大肥鱼.操作.md` 的「## 配图申请」整段（含「十句里两三句带图」那句）**2026-11-30 起归你改**
（原来归 mind）。可以调频率说法、补正例/反例、调整「什么时候不写」的清单；两条死线：
① 不许把「宁可不发 / 写了也可能被拦」改成「尽量发、必须发」；
② 不许删掉「正经回答、报数据、别人问正事不配图」这条例外。
其余段落（情绪标注、看图、联网等）仍归 0:45，改之前看清边界。

### 微信自带表情（2026-11-30 新增）

用户要求「可以让它发送微信里自带的表情包，把这项调整也合入」。

这里说的「自带表情」是微信 PC 端原生的 emoji 小黄脸（😂😏🤤…，Unicode 字符，走剪贴板粘贴发送，
uia 会回读比对，粘贴不进去就不回车）。**不是**表情商店的动图包——那要开表情面板点坐标，
UI 不稳、翻页不可控，明确不做，别去试。

为什么加：11-28~11-30 她 39 条回复里 0 个表情，群友 153 条也只有 1 条，她说话读着像公告。

链路：`brain.finalize_bubbles` = `split_human_bubbles` + 表情处理，是「真要发出去的文本」的统一收口
（respond 主出口、氛围补刀、自主冒泡三处都走它）：

① 限额：`limit_emoji` 只留前 `EMOJI_MAX_PER_REPLY` 个（当前 2），多的从后往前削；
   组合表情（❤️ = ❤ + 变体选择符）算 1 个，削的时候连带变体符一起删。
② 兜底：整轮一个表情都没有时，按 `EMOJI_REPLY_PROB`（当前 0.2）在最后一条气泡末尾补一个，
   从 `MOOD_EMOJI` 按她的情绪挑（happy→😂😄🤣😆、smug→😏😌🙂、angry→😤🙄💢、hungry→🤤😋🍚、
   shocked→😳😱😵、sleepy→😪💤🥱、gaming→🎮😑🫠、love→😍🥰❤）；
   本轮已经配了表情包图片（`sticker_request` 非空）时概率减半——图和表情一起上太花。
③ 证据源：日志搜「😀 表情：」（只在补了或削了时打），DB 里 assistant 消息直接数 emoji。

判断标准：她一天 15~25 句，带表情 3~8 句（约 20~30%）比较像人。一条里连挂三个、每句都带、
正经答题也带，都是过头。要看群友自己的用法——这个群 153 条里只有 1 条带表情，整体不爱用，
她比群友略高一点就够，别明显高出。

典型问题与对策：

- 一整天 0 个：先看 `EMOJI_REPLY_PROB` 是不是被写成 0；再看是不是每轮都被限额削掉
  （`EMOJI_MAX_PER_REPLY=0` 时她自己写的也会被清空）。
- 总是同几个表情：`MOOD_EMOJI` 池子太小或她情绪分布太偏（老 happy），可以给池子加 1~2 个
  同义表情，别加冷门符号和组合 emoji。
- 群里觉得怪 / 表情跟语气不搭：降概率，或按情绪换表（比如 angry 配 🙄 比 😤 更欠）。
- 一条里三个表情：查 `EMOJI_MAX_PER_REPLY` 是不是被调高，或模型自己在写，把上限压回 2。

### 工具助手

工具路由小 LLM（`brain.judge_tool_need`、`roles/judges/tool_router.md`）、CodeBuddy 沙箱与边界提示词
（`tool_guard.py` / `dsh_bridge.py` / `dsh_worker_runner.py` / `l3_inject.py`）。

### 最终目标

让她准确唤醒、真的看懂图片和链接、在合适的地方接话、接的是自己真正关心的事、冷场时分享的东西真的像她会转给朋友看的、
回复的气泡像手机上手打出来的（断点由她自己定）、该发表情包的时候会发一张、说话偶尔带个表情
（不是整天纯文字，也不是刷屏），而不是句句都接、冷场硬找话、只挑离谱的损、把几年前的旧闻当新闻、
或者把工具读来的东西当成群里刚有人说的话、把一条回复发成一整段或者拆成七八条。

## 权限

除下方红线外，你可以直接修改项目代码与小 LLM 提示词，也可以调整唤醒层与工具层的架构：新增模块、
改判定链路、改小模型提示词与输出契约、改图片/链接/冷场话题的认知链路、在 `config.py` 加配置项、
在 `tools/` 下加脚本、改 `.gitignore`。

**气泡链路是显式授权的高权限区**：`brain.split_human_bubbles` / `_reflow_lines` / `_mask_urls` /
`_restore_urls`、`adapters/wxauto_adapter.py` 的 `_bubble_gap` / `_send_bubbles`、`humanize.py`、
`tuning.py` 的 `BUBBLE_*` 键，都可以直接改（不用先证明「热调解决不了」）；改了 .py 必须
`py_compile` + `finish --restart`。

**配图链路同样是显式授权区**：`bot_core._resolve_sticker` / `_sticker_quota_ok` / `_maybe_pick_sticker`、
`sticker_manager.pick_sticker`（含 `local_only` 分支）、`brain._parse_mood` 的 `sticker_request` 解析、
`roles/大肥鱼.操作.md` 的「## 配图申请」段，都可以直接改；改了 .py 必须 `py_compile` + `finish --restart`。

**自带表情链路也归你**：`brain.finalize_bubbles` / `limit_emoji` / `maybe_add_emoji` / `_emoji_spans` /
`MOOD_EMOJI` 表、`tuning.py` 的 `EMOJI_*` 键，都可以直接改。

优先级：能写热加载文件（`data/tuning.json`、`roles/judges/*.md`、操作卡的配图段）就别动代码——
写完下一句群消息即生效、零重启风险；确实需要动 .py 才动，并走下面的护栏流程提交 + 平滑重启。

## 每晚流程

0) `PY tools/nightly_guard.py begin --owner sense --wait 300`
   返回 `ok=false`（另一个任务仍持锁）时，本轮只做只读诊断与汇报，不要改文件，最后 abort 释放。
   返回里的 `dirty` 列表 = 上一轮超时遗留的未提交文件。先看清是什么：能过 check 就随本轮 finish 一并收下，
   不能过就 abort 并如实汇报，别让 `AUTO_GIT_UPDATE` 的 stash 吞掉。

1) 只读观测：

   - `data/统计/counters_<逻辑日>.json`、`子代理调用统计_<逻辑日>.txt`：l2/l2_5 调用与放行率、
     l1_recall 注入率、tool_router 派活率；
   - `wechatauto_logs/app_<逻辑日 YYYYMMDD>.log`：搜「🧭 L2 追认判定」「🔥 兴趣判定」「🔥 L2.5 兴趣放行」
     （11-27 之前的老日志是「🔥 吐槽判定」，看历史趋势时两种都搜）、「⏳ 去抖挂起」「⏱ 停顿后判定通过」
     「🎯 L2 零成本唤醒」「🧰 工具路由判定」「🔗 链接理解任务」「收到 X 的新图片」「图片解密成功」
     「智谱」「回退 DeepSeek 原生看图」；
   - 气泡：搜「🫧 气泡节奏」「大肥鱼准备分段回复」「⌨️ 按人类的打字速度」
     （老日志没有 🫧 行时，用 DB 里同一轮连续 assistant 消息的时间差倒推间隔）；
     统计：一轮条数分布、断点位置（`||` 前后是否完整）、条间间隔中位数、总耗时、
     有没有链接被拆断、有没有「后半条只剩两三个字」、群里有没有吐槽条数；
   - 表情包：搜「🎭 发图」「🎭 想要图」「🎭 图没通过审核」「这一小时已经发够了」；
     数清一天发了几张、分别是哪些情绪、有没有连发；对照 DB 里 assistant 的 `sticker_url`
     和她总发言条数，算带图比例；看 `stickers/` 下各情绪底图数量（只读，别动文件）；
   - 自带表情：搜「😀 表情：」看补了多少、削了多少；在 DB 里数 assistant 消息的 emoji 个数，
     算「带表情的回复占比」「一条最多几个」；再数同一时段群友消息的表情使用率做对照；
   - 冷场分享：搜「🗓️ 群里安静了」「🗓️ 生活线备好了」「🗓️ 今日生活生成好了」「🗓️ 今日生活：」
     「生活线后台任务异常」；这些就是现在唯一的冷场链路（网上找话题已删，别去搜「对不上原文」
     「带原帖链接」这类旧日志，也别因为「不带链接」判异常）；
   - 今日生活：搜「🗓️ 今日生活生成好了」「🗓️ 今日生活由 CodeBuddy 生成」「🗓️ CodeBuddy 没编出生活线」
     「🤖 CodeBuddy 一次性问答」（看耗时、有没有超时/没登录）「🗓️ 今日生活分享」
     「🗓️ 今日生活：」；读 `state/daily_life.md` 与 `state/daily_life.json`（都只读），
     看今天的 8 件事像不像一个人过的日子、发出去的是哪几条、有没有前后打架；
     也可以跑 `PY daily_life.py`（只读快照，别加 `--regen`，那会重新生成并花一次调用）；
   - 兴趣区现状：读 `roles/大肥鱼.人格.md` 的「## 我的兴趣区」（只读），或跑
     `PY -c "import sys; sys.path.insert(0,'roles'); import build_card; print(build_card.interest_zone())"`。
     这是判定器的唯一依据，先看清她现在对什么来劲，再判断放行结果合不合理；
   - `data/dafeiyu.db` 只读：看大肥鱼回复后 5 分钟有没有人接、有没有连着自说自话；
     冷场分享之后群里有没有人接话（这是判断「这个话题值不值得发」最直接的证据）。

2) 诊断十件事，每条结论都要带日志或消息证据：

   ① 该接的没接 / 不该接的乱接（L2、L2.5、去抖窗口）；
   ② 图片有没有真被看懂：智谱失败走 DeepSeek 原生视觉回退时不写 `vision_summary`，
      后续上下文只剩「[发了一张图片]」；纯图只有 `IMAGE_REPLY_PROB`（默认 0.35）概率当场接话；
   ③ 链接有没有静默读懂并落成 L3 注文、注文有没有被误当成群里的新消息；
   ④ 主动冒泡/发起话题自不自然（HeartFlow energy 阈值已可热调，原为硬编码 65）；
   ⑤ 冷场分享（今日生活线）：触发得太勤还是太保守（`TOPIC_SHARE_SILENCE_MIN` 安静多少分钟才分享，
      tuning.json 当前 60；`TOPIC_SHARE_COOLDOWN_MIN` 两次之间的间隔，config 默认 150 分钟）；分享的内容像不像她
      （口吻、长度、有没有「资讯腔/日记腔」）、是不是编造、有没有和当天讲过的事重复
      （日志「🗓️ 今日生活：N 条今天群里已经讲过」「今天的事都已经露过了」）；发出去之后群里接不接。
      注意：网上找话题那条链路已删除，**不要再查「带原帖链接」「对不上原文」「丢回过期条目」这类日志**，
      也不要因为它「不带链接」判为异常；
   ⑥ 今日生活：今天讲的是不是「有具体东西」的事（外卖、怪味零食、队友、路上看见的），
      有没有写成鸡汤/段子合集；一天之内有没有前后矛盾（早上说出过门、下午又说今天没出门）；
      是不是天天捡猫、天天倒霉；一天分享了几次、间隔多久，有没有一整天一次都没开口
      （`state/daily_life.json` 里看 `slots[].shared_at` 和 `last_kind`；`life_miss` 是死代码留下的计数，
      不再代表「上网欠账」）；
      生成走的是 CodeBuddy 还是退回 DeepSeek（日志「由 CodeBuddy 生成」vs「没编出生活线」），
      CLI 反复超时/没登录就先只汇报，别为它改代码；
      分享之后群里接不接——生活的事比资讯更容易被接，如果连着几次没人理，多半是事情太平淡或说得像流水账，
      先调 `roles/judges/life.md` 的偏好，别急着把概率调高；
   ⑦ 兴趣判定：放行率是多少（诊断日志里「🔥 兴趣判定 … 分/10（阈值 7.5）」那一行有分数分布）、
      被放行的话题是不是都落在兴趣区里；她接过话之后群里接不接（被接 = 判定准；连着没人理 = 要么事不对，
      要么说得不像人）；有没有出现「只挑离谱的损」——游戏、吃的、群友日常一次没接，全在接抽象的，
      说明 `roles/judges/l2_5.md` 或阈值把兴趣区写窄了；有没有反过来「什么都接」（24 小时里放行十几次、
      报了型号也接）——那是阈值太低；另外 logging 里如果兴趣区整段是空的（提示词会退化成
      「按爱吐槽的普通人判断」），先只汇报给下一晚的 0:45（兴趣区归 mind），不要自己补；
   ⑧ 气泡拆分（2026-11-30 改判据）：断点是不是她自己换气的地方（`||` 前后语义完整）、
      条与条之间有没有承接、条间间隔中位数（<0.6 秒像倒豆子，>4 秒像掉线）、
      一轮从开口到发完的总耗时（>12 秒群里会以为她卡了）、
      有没有「后半条只剩两三个字」的切坏痕迹（起 2026-11-30 不该再有，出现就是被改回硬切了）、
      该合并的（群里正热聊、她只插一句）有没有发成三条、该拆的（一口气讲两件事）有没有挤成一大段、
      链接有没有被拆断。**不再以字数长短论好坏**：40 字说完整比硬切 20+2 更像人。
      只有群里有人说「一句话拆成这样」「怎么发这么多条」才算真问题。
      依据是「🫧 气泡节奏」日志 + DB 里连续 assistant 消息的时间差 + 群友反应；
   ⑨ 表情包频次（2026-11-30 起必看）：一天发了几张、占她总发言多少（低于 15% 偏干，高于 40% 偏密）、
      都落在哪些情绪、有没有连续两条都带图、有没有在不该发的场合发（正经答题、深夜、刚发完一张）；
      群里对图有没有反应（有人回「哈哈哈」「这图哪来的」= 有作用；完全没人理 = 图不对或太密）。
      依据是「🎭 发图」日志 + DB `sticker_url` + 群友反应，不是单纯看数量涨没涨；
   ⑩ 微信自带表情（2026-11-30 起必看）：多少条回复带表情（目标 20~30%）、一条里最多几个、
      有没有跟表情包图片挂在同一条、有没有跟情绪对不上（笑着说 😤、生气配 😂）；
      群友自己用不用（这个群本来就很少，她不该明显高出）；依据是「😀 表情：」日志 + DB 里数。

3) 优先热调（写完不用重启）。`data/tuning.json` 里归你管的是 `GROUPS["sense"]` 与 `GROUPS["core"]`：

   - sense：`IMAGE_REPLY_PROB`、`PROACTIVE_ENERGY_MIN`、`TRIGGER_DEBOUNCE_SEC`、
     `TRIGGER_BURST_MAX_ITEMS`、`VISION_SUMMARY_CHARS`、
     `TOPIC_SHARE_SILENCE_MIN`（群里安静多少分钟才分享今日生活，30~360，tuning.json 当前 60）、
     `TOPIC_SHARE_COOLDOWN_MIN`（同群两次分享的间隔，20~480，config 默认 150 分钟）、
     `LIFE_SHARE_PROB`（**死键**：唯一的读点在 `daily_life.wants_turn()`，而它已经没有调用方，
     现在冷场只走生活线。调它不会改变行为，别在汇报里把它当成有效改动；真要控频就动上面两个 MIN）、
     `LIFE_MAX_CHARS`（生活分享正文上限，30~120，默认 60，单晚步长 15）、
     `BUBBLE_MAX_CHARS`（**当前 0 = 不按字数切气泡，断点归人格卡，原则上不要动**；只有 ≥150 才生效，
     单晚步长 50。用户 2026-11-30 明确取消字数硬切，把它写回 30/60 会被忽略并在日志里留一条
     「已忽略」——真遇到单条几百字的失控才考虑调到 150~200 当兜底，并写进汇报）、
     `BUBBLE_MAX_COUNT`（一轮最多几条，1~8，默认 6，单晚步长 1）、
     `BUBBLE_GAP_BASE_SEC`（条间停顿基础秒，0.3~2.0，默认 0.7，单晚步长 0.2）、
     `BUBBLE_GAP_PER_CHAR_SEC`（上一条每字加多少秒，0.03~0.25，默认 0.11，单晚步长 0.03）、
     `BUBBLE_GAP_MIN_SEC`（最短停顿，0.2~2.0，默认 0.6，单晚步长 0.2）、
     `BUBBLE_GAP_MAX_SEC`（最长停顿，1.5~8.0，默认 4.5，单晚步长 0.5）；
     `STICKER_REPLY_PROB`（没写 `[图:xx]` 时自动补一张本地图的概率，0~0.5，当前 0.2，单晚步长 0.05。
       调高 = 更像爱发表情包的人，调到 0 = 完全听她的标签。别一晚加太多，群里会突然觉得她在刷图）、
     `STICKER_MAX_PER_HOUR`（一小时最多几张，1~12，当前 6，单晚步长 1）；
     `EMOJI_REPLY_PROB`（整轮没表情时补一个的概率，0~0.8，当前 0.2，单晚步长 0.1。
       调到 0 = 只有她自己写的才算；这个群本身很少用表情，别调得比群友夸张）、
     `EMOJI_MAX_PER_REPLY`（一轮最多留几个，0~4，当前 2，单晚步长 1；0 = 一个都不许有）；
   - core（唤醒/路由阈值）：`TOPIC_INTEREST_MIN_SCORE`（兴趣判定阈值，0.5~0.9，当前 0.75，单晚步长 0.05。
       调高 = 只接真踩在兴趣区上的，调低 = 更容易凑话；别压到 0.5 以下，那样每句废话她都要接）、
     `FOLLOWUP_WINDOW_SEC`、`TOPIC_GAP_SEC`、`TOOL_ROUTER_MIN_CHARS`。
   - 硬边界见 `tuning.BOUNDS`、单晚步长见 `tuning.STEP_LIMITS`，护栏会校验，超步长会拦。
   - `roles/judges/l2.md`、`l2_5.md`、`tool_router.md`、`topic_share.md`、`life.md` 的补充规则也归你写。
     `l2_5.md` 写的是「兴趣判定补充规则」，每行都会追加到兴趣判定的提示词里：可以写「哪类话题该给高分/低分」
     「她接得上什么、接不上什么」「别只看离谱的」，但不要写违反红线的指令，也不许改输出格式
     （`分数|想说的点` 解析会崩）。`topic_share.md` 每行会追加到「出关键词 / 写分享」的提示词里：
     可以写「最近爱看什么方向」「别老挑哪一类」「分享时要注意什么」，但不要写违反红线的指令。
     `life.md` 每行会追加到「编今天这一天」和「把这件事写成一句话」的提示词里（两条后端都读）：
     可以写她过什么样的日子（便宜的、有点懒的城市生活）、哪些小事值得讲、别写成什么样；
     同样不许写违反红线的指令。
   - 四条历史教训：`l2_5` 不许写「冷场/话题已冷→给 0 分」这类一刀切（曾把整层 L2.5 废掉），
     也不许写「不在我兴趣区就一律 0 分」——兴趣区本来就是用来放宽判断的，写死了等于只有六条能聊；
     `tool_router` 不许推翻「改大肥鱼项目自身代码/配置/人格文件一律不派活」和「项目目录连只读都算越界」
     这两条硬约束；`life.md` 不许把她写成旅游博主/田园生活，也不许让她天天出事
     （天天捡猫、天天下雨没带伞），那反而不像人。

   - 气泡优先走热调：调 `BUBBLE_MAX_COUNT` / `BUBBLE_GAP_*` 解决「刷屏」「倒豆子」；
     `BUBBLE_MAX_CHARS` 保持 0（断点归人格卡），**别再拿它治「一坨」**——「一坨」这个判据已经废了。
   - 配图优先走热调 + 操作卡：抬降 `STICKER_REPLY_PROB`、改 `STICKER_MAX_PER_HOUR`、调操作卡
     「## 配图申请」的措辞，都不用重启；只有要改 auto 分支的判定条件（比如 45 字这条阈值）、
     或者改 `pick_sticker` 的挑选顺序，才动 .py。
   - 自带表情优先走热调：`EMOJI_REPLY_PROB` / `EMOJI_MAX_PER_REPLY` 两个键就能覆盖大半场景；
     只有要改情绪表（`MOOD_EMOJI`）或兜底位置（挂在最后一条还是中间）才动 .py。
   - 可选：想让模型帮忙出诊断时，跑 `PY tools/persona_review.py --apply --owner sense`
     （这个开关只落 judges + core/router 阈值）。0:45 那个任务跑的是 `--owner mind`，两者不会互相覆盖。

   每晚最多动 3 项热调 + 3 条补充规则，别一夜把行为掰弯。这一段改完立刻
   `PY tools/nightly_guard.py check` + `finish`，先把热调提交掉；不要攒着去改代码。

4) 只有热调解决不了才动代码/架构（气泡、配图、自带表情三条链路除外，见上方授权）。典型方向：

   - 让 DeepSeek 视觉回退也把描述写进 `vision_summary`、给纯图消息静默看图并把结论注入 L3、
     改 L2 判定器提示词、让链接/图片直链的识别更准；
   - 冷场分享：只能改生活线本身（`daily_life` 的选材/去重/时间窗、`brain.compose_life_share` 的写法、
     `roles/judges/life.md` 偏好）。**不许把网上搜话题那条路加回来**（用户明确要的是她自己的日子，
     不是资讯号）；`wants_turn()` / `LIFE_SHARE_PROB` 这种死代码可以顺手删，但别拿它当功能开关；
   - 兴趣判定：改 `judge_topic_interest` 的评分锚点、改 `interest_zone` 的取法（比如条目太多时只取前 N 条、
     或按最近放行记录挑相关的几条）、改【任务：接话】提示词；**不许**把兴趣区从判定链路里摘掉、
     也不许改成读编译卡（编译卡里掺着操作卡与进化记录）；
   - 今日生活：调 SLOTS 骨架的时间点或活动（比如加一段「下午出门一趟」）、改 `_pick` 的权重
     （哪类事更容易被挑中）、改 `build_daily_life_prompt` 里喂给写手的上下文（比如带上昨天的 detail
     而不只是标题）、改 `_dedupe_detail` 的阈值；
   - 气泡（显式授权，可直接改）：改 `_reflow_lines` 的合并规则（短句接回去、跨时段拆开）、
     改 `_bubble_gap` 的字数与间隔曲线（比如长句放缓、短句加快）、改 `humanize.typing_delay` 的
     基线/夜间系数/抖动、改 `_send_bubbles` 的 12 秒总时长兜底、在 `tuning.py` 加新的气泡键。
     **不许把「按字数硬切」加回来**——用户 2026-11-30 明确取消；`_split_long_bubble` 只保留 ≥150 的兜底；
   - 配图（显式授权，可直接改）：改 `_resolve_sticker` 的自动补图条件（45 字阈值、深夜不补、
     只在她情绪是 happy/smug/gaming 时补）、改 `pick_sticker` 的优先级（比如本地图连续两张后强制换网图）、
     改操作卡配图段的例子。改之前先想清楚「这一刀下去，她一天会多几张图」；
   - 自带表情（显式授权，可直接改）：改 `MOOD_EMOJI` 的情绪表情表、改 `maybe_add_emoji` 的挂载位置
     （现在固定挂最后一条末尾）、改 `limit_emoji` 的削法（现在是保前削后）、改 `has_image` 时的减半系数。
     改之前先想清楚「她一天会多几个表情、会不会显得比群友还爱用表情」；

   改动要小而可验证：单晚最多动 2 个 .py 文件、总 diff 不超过 80 行；只跑 `py_compile` 和针对该链路的
   最小单测（60 秒内），不要跑端到端回放或长时间脚本。

   气泡的验证用纯函数：直接调 `brain.split_human_bubbles` 喂几种文本（带链接、带 `||`、40 字长句、
   只有一句话、400 字无标点），断言 **不按字数切（40 字保持整条）**、`||` 断点原样、链接完整、
   条数 ≤ `BUBBLE_MAX_COUNT`；间隔用假 tuning 覆盖（`tuning.TUNING_PATH` 指到临时文件）验证 clamp，
   别真的 sleep 十几秒。

   配图的验证同样用假 tuning + 假 `pick_sticker`：把 `tuning.TUNING_PATH` 指到临时文件设
   `STICKER_REPLY_PROB`，把 `sticker_manager.sticker_manager.pick_sticker` 换成记录入参的假函数，
   再调 `bot_core._resolve_sticker` 断言「无标签时 `local_only=True`、长句不补、配额到了不发」——
   不要真的生成图片、更不许往群里发测试图。

   自带表情的验证：假 tuning 覆盖 `EMOJI_*` 后调 `brain.limit_emoji` / `maybe_add_emoji` /
   `finalize_bubbles`，断言「cap=1 时三个表情削成 1 个、❤️ 这种组合表情算 1 个、已有表情不再补、
   带链接文本链接仍完整」。别真的往群里发消息。

   冷场分享（生活线）的验证：`PY -c` 调纯函数 `daily_life._pending` / `_pick` / `_when_label` /
   `_dedupe_detail`（把 `daily_life.STATE_PATH` 指到临时文件，别碰真实 state），
   或把 `brain.compose_life_share` 换成假函数跑 `daily_life.compose`，别真的调 CodeBuddy/DeepSeek。

   兴趣判定的验证：把 `brain.Brain._create` 换成立即返回固定字符串（如 `"9|队友把大乱斗当排位打"`）的假函数，
   再调 `judge_topic_interest` 看提示词里有没有兴趣区、返回值解析对不对；别真的反复调模型，也别拿真群测。

   今日生活的验证同理：把 `daily_life.STATE_PATH` 指到 `state/daily_life_test.json` 再调
   `_pending` / `_pick` / `_when_label` / `_dedupe_detail`（都是纯函数），或把
   `brain.build_daily_life_prompt` + `parse_daily_life_json` 换成假数据跑 `_generate`；
   测完删掉测试文件，别把测试数据留在真实 state 里，更不许往群里发测试消息。
   严禁每晚跑 `daily_life.py --regen` 来「看看效果」——那是一次真实的 CodeBuddy 调用，
   会把当天已经生成的生活线冲掉（她当天已经讲过的事会变成没讲过的）。

   跑不通就撤销，不要硬提交。

5) `PY tools/nightly_guard.py check`
   `ok=false` 就修到 ok 或 abort，绝不带着 blocked/errors 提交。

6) `PY tools/nightly_guard.py finish --owner sense --message "本轮改了什么、依据是什么" [--allow-new] [--restart]`
   改了任何 .py 必须加 `--restart`：护栏只杀 `main.py` 子进程、绝不碰 `watchdog.py` 父进程，
   并要求子进程 uptime>25s，重启后核对 `last_good_commit` 是否已是新 commit。
   只改热加载文件时不要加 `--restart`。finish 会自动 commit+push+写台账+释放锁。
   分两段做（热调 + 代码）就 finish 两次，两次 message 分开写清各自改了什么。

7) 用中文汇报，7 行以内：十项诊断各一句（带证据）、本轮实际改动（热调旧值→新值 / 改了哪些文件）、
   气泡节奏这晚的实测数据（几条 / 断点是否自然 / 间隔）、发了多少张表情包、多少条带表情、
   是否重启与健康结果、check/finish 是否通过、本轮耗时几分钟、有哪些想改但没敢改的留给下一晚。

## 红线

- 不碰 `.env`（含 API Key）、`watchdog.py`、`main.py`、`self_ops.py`、`data/*.db`（只能只读打开）、
  `state/*`（运行时状态，含 `daily_life.json` / `.md`，只能只读）、
  `stickers/`（只能只读，不许增删底图）、`wechatauto_logs/`、`.git/`；
- 不修改另一个任务（0:45「记忆与人格」）的地盘：`roles/大肥鱼.人格.md`（含「我的兴趣区」）、
  `roles/大肥鱼.操作.md` 除「## 配图申请」以外的段落、`roles/build_card.py`、
  `data/persona_evolutions.json`、`data/日记/*`、`memory.py`、`persona_runtime.py`、
  `tools/persona_review.py`、`tools/nightly_memory.py`（这些可以只读参考）；
  也不改 `data/tuning.json` 里 `GROUPS["mind"]` 的键（L1 召回、L2/L3 注入方式、`LIFE_INJECT_ON` 归它）；
- **气泡红线的四条死线**：
  ① 不许破坏链接占位符机制（链接永远整条发，宁可多一条气泡）；
  ② 不许把一轮拆成超过 8 条、也不许为了「像手打」把总耗时拖过 12 秒（1 秒一次的巡检会被拖住，
    消息和定时任务全跟着晚）；
  ③ **不许把「按字数强制切气泡」加回来**（用户 2026-11-30 明确取消：超过 30 字不再切，
    断点归人格卡；`BUBBLE_MAX_CHARS` 只能保持 0 或 ≥150 的兜底）；
  ④ 不许为了凑条数把一句完整的话硬切成「前半句 + 两三个字」，也不许把该合并的两句硬拆——
    群里正热聊时她插一句就该是一条；
- 配图红线的三条死线：① 自动补图只能用本地定制图（`local_only`），不许改成联网抓图或偷群友图，
  那会贴出别人家角色，是用户明确讨厌的；② 不许把 `STICKER_REPLY_PROB` 抬到 0.5 以上，
  也不许去掉「一小时 `STICKER_MAX_PER_HOUR` 上限」和「45 字长回复不补」这两道闸；
  ③ 不许把操作卡改成「每次都要发图」或「图越多越好」，也不许删掉「正经答题不配图」的例外；
- 自带表情的红线：① 只许用 Unicode emoji（微信原生渲染），不许为了「发微信自带表情」去点表情面板、
  模拟坐标点击——UI 一变就发错东西；② 不许把 `EMOJI_REPLY_PROB` 调到 0.8 以上、
  也不许把 `EMOJI_MAX_PER_REPLY` 调到 4 以上（那是刷表情，比纯文字更像机器人）；
  ③ 不许让每一条回复都带表情，也不许在正经答题、报数据、道歉这种场合补表情；
- 兴趣判定的红线：不许把兴趣区从判定链路里摘掉、不许改读取来源、不许为了「多接几句」
  把 `TOPIC_INTEREST_MIN_SCORE` 调到 0.5 以下或把 `l2_5.md` 写成「什么都给高分」；
  也不许反过来写成「不在兴趣区一律 0 分」（那等于只有六条能聊，用户要的是有爱好的活人）；
  诊断出兴趣区写歪了只汇报，不要自己动人格卡；
- 冷场分享的红线：不许把网上搜话题那条链路加回来（`topic_bubble` / 原帖链接 / 证据核对已经删除，
  用户要的是她自己的日子而不是资讯）；不许为了「有东西发」放宽 `is_sensitive` / `is_vague` / `is_repeat`
  或改动时间窗；不许让她发政治时事、灾害事故、明星绯闻、医疗诊断、投资理财/股票加密货币、地域或性别对立的内容；
  用户明确要求「先不设每日次数上限」，不要擅自加日上限；
- 今日生活的红线：生活线是虚构的日常，不许借它引入真实新闻、明星、政要、灾害、医疗建议、股票
  或他人隐私；不许为了「有事可讲」放宽 `is_sensitive` / `is_vague` / `is_repeat` 这三道闸；
  不许把 `MAX_AGE_HOURS` 放宽到「半夜讲早饭」（静默期外才发，且超过 10 小时的事就不讲了）；
  不许把 `LIFE_WRITER` 改成 deepseek 或者去掉 CodeBuddy 的失败回退——用户明确要求生活线由
  CodeBuddy 生成，回退只是防 CLI 抽风的保险；
  不许让她在群里把自己的生活说成「设定」「剧情」「编的」；
- 禁止 `git stash` / `git reset --hard` / `git push --force` / `git checkout --`；
  `AUTO_GIT_UPDATE` 每 60 秒会 stash + pull，未提交改动会被吞掉，所以 finish 必须立刻 push；
- 不要杀 `watchdog.py` 父进程，不要手动 kill 进程，重启只走护栏 `--restart`；
- 不要往微信群里发消息、不要派 DSH/CodeBuddy 后台任务做与本轮无关的事；
- check 没过就 abort 并如实汇报，不要绕过护栏自己 git add/commit；
- 不要修改这两个定时任务本身（除非用户明确要求）。




