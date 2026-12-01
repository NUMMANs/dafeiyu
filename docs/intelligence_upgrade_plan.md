# 大肥鱼（Smila_FZ）智能升级任务开发文档

> **目标分支**：`Smila_FZ`  
> **设计原则**：**高智商、低臃肿、可插拔、可降级**。所有新能力以独立小模块（单文件 ≤ 300 行）接入，默认提供 `.env` 开关，外部依赖缺失或超时时自动平滑回退，绝不阻塞主群聊循环，不破坏现有的生活线（`daily_life.py`）、实事简报（`practical_brief.py`）与 CodeBuddy 沙箱工兵链路。

---

## 一、任务总览与优先级排期

| 编号 | 优先级 | 任务名称 | 核心目标 | 预计新增/改动文件 |
| --- | --- | --- | --- | --- |
| **T1** | P0 | Prefix Cache 缓存命中率修复 | 修复 `tools` 切换与 L3 滑窗导致的缓存击穿，直接降本提速 | `brain.py` |
| **T2** | P0 | 发语音模块（TTS） | 支持 `/语音` 与“用语音说”自动合成语音发群 | `voice_tts.py`（新）、`bot_core.py`、`config.py`、`adapters/` |
| **T3** | P1 | 语义混合记忆 + 群友画像卡 | 解决字面匹配失忆问题，让机器人真正“认识”每个群友 | `memory.py`、`user_profiles.py`（新）、`brain.py` |
| **T4** | P1 | 群文件（PDF/Office）与动态网页解析 | 读懂群友发的文档附件与公众号/知乎/B站动态网页 | `file_reader.py`（新）、`adapters/wxauto_adapter.py`、`dsh_worker_runner.py` |
| **T5** | P2 | 快慢双脑按需思考路由 | 闲聊秒回吃缓存，难题/核查/推理自动切慢思考或 CodeBuddy | `brain.py`、`config.py` |

---

## 二、分任务详细开发规范

### T1（P0）：Prefix Cache 前缀缓存命中率修复

#### 1. 现状根因
1. **`tools` 数组每轮来回变化**（`brain.py:1463-1479`）：普通闲聊传 7 个工具、命中前置搜索变成 6 个、看图/兴趣接话/任务播报变成 0 个。服务端将 `tools` 拼在 `system` 之前，只要 `tools` 列表变动，后面数万 token 的 L3 历史前缀缓存立即失效。
2. **L3 满预算后的逐条滑窗**（`brain.py:875-891`）：当群历史超过 `L3_INJECT_MAX_TOKENS`（90k）时，每多 1 条新消息就挤掉最旧的 1 条，导致开头 token 偏移，整段 90k 前缀每轮全部 MISS。
3. **异步看图原地改写旧历史**：图片先入库 `[发了一张图片]`，几秒后异步 `UPDATE` 原行内容，破坏该行之后的所有前缀一致性。

#### 2. 改动要求
- **固定 `tools` 列表**：在 `brain.py` 的 `reply()` 中，只要走文本模型调用，始终传入同一份固定不变的 `SEARCH_TOOLS`。
  - 命中 `used_search`、`interest_hint`、`job_report` 或不希望调工具时，**不再删减 `tools`**，改为传入 `kwargs["tool_choice"] = "none"`。
- **L3 超预算分块对齐裁剪**：修改 `_select_l3_history()`：
  - 超出 `L3_INJECT_MAX_TOKENS` 时，不再逐条裁剪，而是按**固定块大小**（如每次按 `id` 向下对齐多砍掉 `L3_EVICT_BLOCK = 40` 条或 15% 预算余量），保证截断起点在接下来几十轮对话中保持不变。
- **看图摘要追加策略（可选优化）**：对已进入更早历史且超过 2 分钟的图片，调用 `inspect_group_image` 重看时不原地改写旧历史行，直接作为当前轮的 `tool` 返回结果使用。

#### 3. 验收标准
- 连续 5 轮群聊（交替包含普通闲聊、前置搜索、L2.5 兴趣接话）日志中 `prompt_cache_hit_tokens / prompt_tokens` 稳定达到 **80% 以上**。
- `py_compile brain.py` 通过，且 `tool_choice="none"` 在当前 DeepSeek 网关返回正常（若网关不支持 `tool_choice="none"` 则自动降级回退并记录一次 warning）。

---

### T2（P0）：发语音模块 `voice_tts.py`

#### 1. 引擎选型与平台边界
- **默认引擎**：`edge-tts`（微软在线神经语音，零显卡、零 API Key、免费、中文自然，`pip install edge-tts`）。
- **扩展接口**：预留 `TTS_BACKEND=edge|custom_http`，便于后续接入火山豆包 TTS / Fish Audio / 本地 GPT-SoVITS 克隆音色。
- **平台发送差异**：
  - **Windows PC 微信（`wxauto`）**：PC 微信不支持将音频伪装成手机绿色语音气泡，通过 `SendFiles` 发送 `.mp3` 音频文件卡片（群里可直接点击播放，零风控、不占麦克风）。
  - **QQ（NapCat / OneBot 11）**：原生支持 `{"type": "record", "data": {"file": "base64://..."}}` 真语音条。
  - **Web 控制台**：通过 `/uploads/tts_*.mp3` 返回音频链接，前端可用 `<audio controls>` 直接播放。

#### 2. 模块接口（新建 `voice_tts.py`）
```python
def synthesize_speech(
    text: str,
    *,
    voice: str = "",
    rate: str = "",
    out_dir: Path | None = None,
) -> tuple[Path | None, str]:
    """将纯文本合成为 mp3 文件（清洗 emoji/URL/Markdown，限长 300 字），返回 (文件路径, 状态说明)。"""
```
- 内置文本清洗：剥离 URL、Markdown 符号、`||` 气泡分隔符、颜文字与多余标点，防止读出“斜杠/井号”。
- 自动清理过期临时文件：`data/uploads/tts_*.mp3` 保留最近 30 个或 24 小时内文件。

#### 3. 配置项（`config.py` & `.env.example`）
```env
ENABLE_TTS=true
TTS_BACKEND=edge
TTS_VOICE=zh-CN-XiaoyiNeural
TTS_RATE=+5%
TTS_MAX_CHARS=260
```

#### 4. 触发方式（`bot_core.py`）
- **快捷指令**：`/语音 内容`（或 `/念 内容`）→ 直接合成 `.mp3` 并作为 `BotResponse.file_path` 发出。
- **自然语言触发**：当群友 `@大肥鱼` 且消息包含「用语音说 / 语音回复 / 发条语音 / 念一下 / 读出来」时，正常生成回复后自动调用 `synthesize_speech(reply.text)`，文字与语音文件一并发出。
- **适配器支持**：
  - `adapters/wxauto_adapter.py`：确认 `resp.file_path` 在普通回复路径也会调用 `_safe_send_file` 发送。
  - `adapters/qq_onebot_adapter.py`：若 `resp.file_path` 后缀为 `.mp3/.wav/.amr`，拼装 OneBot `record` 语音段发出。

#### 5. 验收标准
- `synthesize_speech("测试一下语音播报")` 在 3 秒内生成非空 `.mp3` 文件。
- 群里发 `/语音 兄弟们开黑了` 与 `@大肥鱼 用语音锐评一下亚索` 均能正常产出并发送音频；未安装 `edge-tts` 时优雅降级为纯文字回复，不崩溃。

---

### T3（P1）：语义混合记忆 + 群友画像卡

#### 1. 现状痛点
- `memory.py` 仅使用中文 2 字滑窗 + IDF 匹配，换个同义词就召回失败。
- 识海节点呈碎片化，缺少按群友个体聚合的长期人物画像。

#### 2. 改动要求
- **语义混合召回（`memory.py`）**：
  - 为 L1 节点增加可选的向量字段（独立存放在 `state/mind_vectors.json`，不污染 `mind_graph.json` 可读性）。
  - Embedding 后端二选一（配置 `MEMORY_EMBED_BACKEND=zhipu|local|off`）：
    - `zhipu`：复用已有 `ZHIPU_API_KEY` 调用 `embedding-3`（极便宜，零本地内存占用）；
    - `local`：使用 `fastembed`（ONNX 量化 `BAAI/bge-small-zh-v1.5`，无需 PyTorch）。
  - 召回打分改为混合分数：`final_score = 0.55 * cosine_sim + 0.45 * literal_idf_score`，并保留原有衰减与权重上限；向量不可用时无缝退回纯字面召回。
- **群友画像卡（新建 `user_profiles.py`）**：
  - 数据落盘 `state/user_profiles.json`，按 `(group_id, sender)` 存储每人 ≤ 60 字的精炼画像（如：`常玩LoL打野/原神6年老玩家、傍晚值班、爱立flag`）。
  - 更新时机：夜间记忆复盘任务（或 `tools/nightly_memory.py`）基于当天聊天增量更新，不增加白天对话延迟。
  - 注入方式：在 `brain.py` 的 `_build_turn_context()` 中，**只注入当前发言人 1 人的画像**（约 +25 tokens），放进最后一条 `user` 动态块，不破坏 `system` 前缀缓存。

#### 3. 验收标准
- 存入记忆「老王在深圳写 Go 后端」，用「老王平时写啥代码」查询能够稳定召回 Top-1。
- 群友发言时动态上下文仅增加 ~30 tokens 的个人画像，且零错误归属。

---

### T4（P1）：全能群文件与动态网页解析

#### 1. 群文件读取（新建 `file_reader.py`）
- 引入微软开源 **`markitdown`**（`pip install markitdown`），支持 `.pdf` / `.docx` / `.xlsx` / `.pptx` / `.csv` / `.txt` / `.md`。
- 提供统一接口 `extract_file_summary(file_path: Path, max_chars: int = 3000) -> str`：
  - 限制单文件大小 ≤ 15MB，超长文档自动截取目录/首尾关键段。
  - 在 `adapters/wxauto_adapter.py` 接收到群文件消息时，将文件路径登记到 `pet_engine`（或近期文件缓存），并在后台静默提取要点写入 `l3_inject.py`（TTL 6 小时），群友说「总结一下刚才那个 PDF / 表格」即可直接回答。

#### 2. 动态网页去噪正文提取（升级 `dsh_worker_runner.py` / `link_reader.py`）
- 现有 `_fetch_page_text()` 对 JS 渲染页面（知乎、公众号、B 站专栏、小红书、SPA 站点）抓取效果差。
- 升级抓取链路（按优先级降级）：
  1. 先尝试轻量直抓；若正文长度 < 150 字或疑似 JS 空壳，自动走 **`https://r.jina.ai/<url>`** 提取干净 Markdown 正文（零浏览器依赖，15 秒超时）。
  2. 若仍失败且启用了 CodeBuddy，再交由 CodeBuddy 沙箱工具抓取。

#### 3. 验收标准
- 传入测试 `.pdf` / `.xlsx` / `.docx` 能正确抽出干净中文文本并写入 L3 注文。
- 传入一个常见 JS 渲染文章链接，能正确拿到正文摘要且不阻塞主线程。

---

### T5（P2）：快慢双脑按需思考路由

#### 1. 设计思路
- **快脑（默认，System 1）**：日常闲聊、吐槽、接梗、看图搭话，保持 `thinking: disabled`，低延迟、低成本、高缓存命中。
- **慢脑（按需，System 2）**：仅当消息命中复杂推理意图时触发：
  - 触发特征：明确要求「算一下 / 推导 / 对比优缺点 / 帮我排错 / 深度分析 / 核查真假且问题复杂」或字数较长且含明显逻辑/代码/数值计算问句。
  - 执行策略：
    - 开启 `thinking=True`（增大 `max_tokens` 至 2048，防止思考链吃光正文）**或**直接委托 CodeBuddy 深度查证；
    - 思考结果不直接长篇贴群，严格遵循群聊口吻输出精炼结论（必要时附详细 `.txt`）。

#### 2. 配置项（`config.py`）
```env
ENABLE_SMART_THINKING=true
SMART_THINKING_MAX_TOKENS=2048
```

#### 3. 验收标准
- 普通闲聊 100% 走快脑（响应 < 3s，无思考 token 消耗）。
- 数学/逻辑/排错提问自动触发慢脑，准确率明显提升且输出不含 `<think>` 泄漏。

---

## 三、依赖变更与部署步骤

### 1. `requirements.txt` 增量依赖
```text
edge-tts>=6.1.12
markitdown>=0.1.0
```
（如启用本地语义向量再额外安装 `fastembed>=0.4.0`；使用智谱 `embedding-3` 则无需新增本地模型依赖。）

### 2. 开发与合入顺序建议
1. **阶段一（核心提效 + 语音）**：先落地 **T1（缓存修复）+ T2（`voice_tts.py`）**，单测与在线群测通过后提交推送 `Smila_FZ`。
2. **阶段二（记忆与文档）**：落地 **T3（语义记忆 + 群友画像）+ T4（`MarkItDown` 群文件 + 动态网页提取）**，实测召回率与文档解析后推送。
3. **阶段三（深度推理）**：落地 **T5（快慢双脑路由）**，结合调用日报观察耗时与 token 成本微调触发阈值。

### 3. 统一验收红线
- 全仓库所有 `.py` 文件必须通过 `python -m py_compile`。
- 任何新增可选依赖（`edge-tts`、`markitdown`、`fastembed`）均需使用懒导入 + `try/except ImportError` 优雅降级，确保未安装新包的旧环境升级代码后**依然能正常启动不报错**。
- 严禁修改受保护的 `.env`、`data/`、`state/` 目录并提交至 Git。
