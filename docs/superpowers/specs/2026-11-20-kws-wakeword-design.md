# 唤醒词：固定词表 + 可切换（免费 KWS 方案）

日期：2026-11-20
状态：待批准

## 为什么做

现在唤醒词写死在 `wake_profile()` 里：中文只能是"小鸭小鸭"，英文只能是"Hey Ducky"。用户希望能有**几个固定唤醒词可选**，随时换一个顺口的。

## 目标

- 提供一组固定的中文唤醒词，可在对话里或网页控制台切换
- 全部免费：不训练模型、不购买第三方服务、不依赖云端
- 切换后无需重启语音进程，正在进行的对话不受影响
- 没有词表以外的输入通道（LLM 只能从白名单里选）

## 非目标

- 不做"任意词随口定"（那需要训练或付费）
- 不改服务端 ASR / LLM / TTS
- 不改变唤醒后的应答语和提示音

## 反目标（做了就算失败）

- 切换后设备叫不醒，且无法远程恢复
- 唤醒误触发明显变多（安静环境每小时 > 2 次）
- 运动控制出现丢帧、卡顿或动作中断

## 约束（已实测）

| 项 | 数值 |
|---|---|
| sherpa-onnx KWS 3M int8，板端 RTF | 0.288（单线程约占 1 核 28%） |
| 峰值内存 | 78MB |
| 模型冷加载 | 7.8s |
| 双线程 | 更慢（RTF 0.308，CPU ×3）→ 必须单线程 |
| 现有语音进程待机占用 | ~104% 一个核 |

结论：KWS **替换**现有唤醒词检测器，不与它并行跑；单线程；常驻加载。

## 方案对比

| 方案 | 免费 | 任意词 | 代价 | 结论 |
|---|---|---|---|---|
| **sherpa-onnx KWS** | ✅ | ✅ | 替换检测器，28% 核 | **采用** |
| 自己训练 ONNX 分类器 | ✅ | 每词一次训练 | 1-2 天/词，中文质量不确定 | 以后需要再叠加 |
| 听词 Voicute | ❌ ¥65/词 | ✅ | 付费，模型质量未验证 | 否决（不免费） |
| ModelScope 小云小云 | ✅ | ❌ 固定词 | 750K FSMN-CTC，要自己写推理 | 否决（不灵活） |

## 设计

### 1. 检测后端抽象

保留 `wakeword_manager.py` 的**采集层**（sounddevice 流、与 AEC 共享麦克风、`input_transform` 增益、`on_audio` 旁路），只把"窗口 + mel/embedding/分类器"换成"流式喂帧 + KWS 解码"。

```python
class WakeBackend:            # 接口
    def feed(self, samples) -> str | None   # 16k 单声道 float32[-1,1]
    def reset(self) -> None
```

- `ClassifierBackend`：现有逻辑，一字不改地包进来
- `KwsBackend`：持有 `sherpa_onnx.KeywordSpotter` + 一个 stream

选择后端由 `wake_profile()` 返回的 `backend` 字段决定，默认 `kws`。

### 2. 词表清单

新文件 `python/wake_words.json`，tokens **预先生成好写死**，板端不需要 pypinyin / sentencepiece：

```json
{
  "kws_model": "kws/zh-en-3M",
  "words": [
    {"id": "xiaoya",     "lang": "zh", "text": "小鸭小鸭",   "tokens": "x iǎo y ā x iǎo y ā", "boost": 0, "threshold": 0.25},
    {"id": "nihaoxiaoya","lang": "zh", "text": "你好小鸭",   "tokens": "n ǐ h ǎo x iǎo y ā",  "boost": 0, "threshold": 0.25},
    {"id": "shouweiya",  "lang": "zh", "text": "守卫鸭",     "tokens": "sh ǒu w èi y ā",      "boost": 0, "threshold": 0.25},
    {"id": "nihaoshouweiya","lang": "zh", "text": "你好守卫鸭","tokens": "n ǐ h ǎo sh ǒu w èi y ā", "boost": 0, "threshold": 0.25}
  ]
}
```

- 新增词 = 加一个条目（服务端或本地用 `sherpa-onnx-cli text2token` 生成 tokens 后粘进去）
- `threshold` 每词可调，用于压误唤醒

**子串冲突**："你好守卫鸭"包含"守卫鸭"。同一段音频里两个都命中时，只在 800ms 窗口内报最长词，短词丢弃。

**语言与区域范围（评审补充）**：`wake_profile()` 现有三档不能动 —— `cn` → `xiaoya.onnx`、`global` → `hey_ducky.onnx`、自定义 `ota_url` → `hi_luka_qwen.onnx`，`tests/test_xiaoya_wake.py` 会断言这个矩阵。因此：

- 清单条目带 `lang`，**只有与当前区域语言匹配的条目才进入可选集合**
- `wake_word` 是**覆盖项**，不是唯一来源：为 `null` 或不属于当前语言时，完全退回现有行为
- 语言为 `en` 时后端固定为 `classifier`，不启用 KWS（不提供 `en.phone` 派生 tokens，避免第二套英文关键词数据）
- 现有两个分类器模型与 `hi_luka` 全部保留，区域切换测试矩阵不变

### 3. 配置与切换

- `voice_config.py`：`DEFAULTS` 增加 `wake_word`（默认 `null` = 词表第一个）；`validate()` 校验必须为 `null` 或清单里的 `id`
- `wake_profile(config)` 优先用 `wake_word` 指定的词，返回 `wakeword` 字典时带上 `backend`、`keywords`（该词的 tokens 行）
- 切换入口：
  - 语音：`self.set_wake_word`（新增 MCP 工具，`common`），`Application.mcp_set_wake_word(word_id)`
  - 网页：`POST /api/voice/wake-word`（复用 `voice_region.py` 的 origin 校验写法）
- 切换流程（在语音进程内完成，不重启）：
  1. 校验 `word_id` 在白名单且 tokens 全部存在于 `tokens.txt`
  2. 用新 tokens **先建一个 stream 试一下**（这一步不涉及模型加载，毫秒级）
  3. 试成功才写 `voice_config.json`，失败直接回复失败、配置不动
  4. 换掉当前 stream（保留 spotter 实例），回复"好，现在叫我 X"
  5. 先回复、切换延后 1.5s，避免切断 TTS

**关于 ≤3s**：`KeywordSpotter` 只在语音进程启动时创建一次（7.8s 冷加载），之后切词只是 `create_stream(tokens)`，不重载模型。这是本设计能同时满足"低 CPU"和"秒级切换"的关键，`_init_wakeword()` 只在**首次启动**和**区域/语言变化**时调用。

**状态限制**：切换只在 IDLE 状态执行。若正在对话/播放，先记下目标词，回到 IDLE 后再应用，并提示"下次叫我 X"。

### 4. 失败回退

- 切换是"先验证、后落盘"，所以**不会**出现配置写成功但模型加载不了的状态
- 启动时的解析链（每次语音进程启动都跑）：
  1. `wake_word` 指定的词，tokens 校验通过 → 用它
  2. 否则用清单里第一个通过的词
  3. 全都不通过 → `enable_wakeword=false` 并打日志，仍可用网页/App 操作
- 不需要 `wake_word_previous` 字段：因为坏状态从不落盘
- 保留 `enable_wakeword: false` 的现有开关，作为最后的兜底

### 5. 与运动控制共存

- `num_threads=1`（实测双线程更差）
- 语音进程已有 `OPENBLAS_NUM_THREADS=1`，保持
- 观测指标：切换后 10 分钟内 `Duck.*` 工具调用的延迟与 `GetStatus` 响应；异常则把 KWS 线程 `nice` 调高（+5）

## 验证

### 板端功能

1. 四个词逐一唤醒 10 次，记录成功率与首帧延迟
2. 静音 30 分钟，记录误唤醒次数
3. 播放背景对话 30 分钟，记录误唤醒次数
4. 对话中切换唤醒词：确认回复正常、1.5s 后生效、当前会话不被切断
5. 故意把清单里某个词的 tokens 改坏，确认启动时跳过它、回退到下一个可用词
6. 切换后立即做一次站立/前进，确认运动无异常

### 验收标准

- 主词唤醒成功率 ≥ 90%，首帧延迟 ≤ 1s
- 安静环境误唤醒 ≤ 1 次/小时
- 切换生效 ≤ 3s（换 stream，不重载模型），无需重启容器
- 切换失败时配置不变，设备仍能被唤醒
- 整机 load 不高于 3.5（4 核）

## 范围决定（评审补充）

- **网页控制台第一期只做接口**，不改 `assets/` 里那套手写 UI（`mobile.html` / `mobile-binding.js` 等，有 Playwright 测试和哈希清单守护）。现有控制台已经在展示 `wake_phrase`，只要 `region_status()` 返回新词就会自动显示，不需要改前端。可视化选择器留到第二期。
- **英文/global 区域只做 classifier 后端**，不生成 `en.phone` 派生 tokens，避免维护第二套关键词数据。

## 留给实现者的判断

- 词表最终放哪几个（建议：小鸭小鸭、你好小鸭、守卫鸭；"你好守卫鸭"视误唤醒情况保留）
- 是否需要同时保留 `ClassifierBackend` 作为可选回退（建议保留，成本很低）
- 网页控制台是否要展示当前唤醒词（建议展示，复用 `region_status`）
