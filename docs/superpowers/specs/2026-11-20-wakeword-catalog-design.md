# 唤醒词：多模型固定词表 + 可切换（本地训练 ONNX）

日期：2026-11-20
状态：待批准
替代：`2026-11-20-kws-wakeword-design.md`（KWS 方案，已弃用，理由见"方案对比"）

## 为什么做

现在唤醒词写死在 `wake_profile()` 里：中文只有"小鸭小鸭"，英文只有"Hey Ducky"。希望能有**一组固定词可选**，随时换一个顺口的，而且全部免费、不依赖云端。

## 目标

- 提供一组中文唤醒词，可在对话里切换
- 换词不用重启语音进程，正在进行的对话不受影响
- LLM 只能从白名单里选，不能输入任意词
- 全部本地：训练在本机完成，运行时零联网

## 非目标

- 不做"任意词随口定"（那需要在线训练服务或 KWS）
- 不改服务端 ASR / LLM / TTS
- 不改唤醒后的应答语和提示音

## 反目标（做了就算失败）

- 切换后设备叫不醒，且无法远程恢复
- 误唤醒明显变多（安静环境每小时 > 2 次）
- 运动控制出现丢帧、卡顿或动作中断

## 方案对比

| 方案 | 免费 | 任意词 | 板端改动 | 结论 |
|---|---|---|---|---|
| **本地训练 ONNX 分类器** | ✅ | 每个词训一次 | 极小（现有检测器不变） | **采用** |
| sherpa-onnx KWS | ✅ | ✅ | 替换检测器，+28% 一个核 | 弃用：CPU 代价换来的灵活性这里用不上 |
| 听词 Voicute | ❌ ¥65/词 | ✅ | 小 | 弃用：不免费 |
| ModelScope 小云小云 | ✅ | ❌ | 要自写推理 | 弃用：词固定且不灵活 |

## 为什么板端几乎不用改

现有 `WakeWordManager` 的管线是 `melspectrogram → embedding → 分类头(16×96 → score)`，与 openWakeWord / livekit-wakeword 0.3.0 导出的模型**完全同构**。新模型只要输入形状是 `(batch, 16, 96)`，换掉 `model_path` 和几个阈值参数即可。

## 设计

### 1. 词表清单

新文件 `python/wake_words.json`：

```json
{
  "words": [
    {"id": "nihaoxiaoya", "lang": "zh", "text": "你好小鸭",
     "model": "models/nihaoxiaoya.onnx",
     "threshold": 0.5, "input_scale": 1.0, "stride_seconds": 0.08, "cooldown_seconds": 2},
    {"id": "xiaoya", "lang": "zh", "text": "小鸭小鸭",
     "model": "models/xiaoya.onnx",
     "threshold": 0.5, "input_scale": 1.0, "stride_seconds": 0.08, "cooldown_seconds": 2},
    {"id": "hey_ducky", "lang": "en", "text": "Hey Ducky",
     "model": "models/hey_ducky.onnx",
     "threshold": 0.5, "input_scale": 1.0, "stride_seconds": 0.08, "cooldown_seconds": 2}
  ]
}
```

- 新增词 = 放模型文件 + 加一条清单
- 每个词带自己的阈值/步长，因为不同模型的校准点不同

### 2. 语言与区域范围

`wake_profile()` 现有三档不能动（`cn` → xiaoya、`global` → hey_ducky、自定义 `ota_url` → hi_luka），`tests/test_xiaoya_wake.py` 会断言。

- 清单条目带 `lang`，**只有匹配当前区域语言的条目进入可选集合**
- `wake_word` 是覆盖项：为 `null` 或与当前语言不匹配时，完全退回现有行为
- 现有三个模型全部保留，区域切换测试矩阵不变

### 3. 配置与切换

- `voice_config.py`：`DEFAULTS` 增加 `wake_word`（默认 `null`）；`validate()` 校验必须为 `null` 或清单里存在的 `id`
- `wake_profile(config)` 优先用 `wake_word` 指定条目，返回的 `wakeword` 字典带 `model_path` / `threshold` / `input_scale` / `stride_duration` / `cooldown_sec`
- 切换入口：
  - 语音：`self.set_wake_word`（MCP 工具，`common`）→ `Application.mcp_set_wake_word(word_id)`
  - 网页：`POST /api/voice/wake-word`（复用 `voice_region.py` 的 origin 校验写法），第一期只做接口
- 切换流程（语音进程内，不重启容器）：
  1. 校验 `word_id` 在**当前语言**的白名单内，且模型文件存在
  2. **先构建一次检测器**验证能加载（失败则中止，配置不动）
  3. 写 `voice_config.json`
  4. 替换 `self.config["wakeword"]` 并调 `_init_wakeword()`（已有能力：停旧检测 → 起新检测）
  5. 先回复"好，现在叫我 X"，切换延后 1.5s，避免切断 TTS

**耗时**：新模型 933KB 级，加载 + 起线程约 1-2 秒，远低于语音进程整体重启。

**状态限制**：只在 IDLE 状态执行；正在对话时先记录，回到 IDLE 再应用。

### 4. 失败回退

- 切换是"先验证、后落盘"，坏状态不会写进配置
- 启动解析链（每次语音进程启动都跑）：
  1. `wake_word` 指定且可用 → 用它
  2. 否则用当前语言清单里第一个可用的
  3. 全不可用 → `enable_wakeword=false` 并打日志，仍可用网页/App 操作
- 保留 `enable_wakeword: false` 开关作为最后兜底

### 5. 训练侧（离线，本机）

- 工具链：`livekit-wakeword 0.3.0`（openWakeWord 架构），`model_type: dnn` 保持 `(16,96)` 输入
- 正样本：`edge-tts` 生成（8 个中文音色 × 语速/音调/音量组合），16 kHz 单声道，命名 `clip_######.wav` 后被 `generate` 阶段识别为已完成并跳过
- 负样本：管线自带的对抗负样本（英文 Piper）；有需要再加 `custom_negative_phrases`
- 背景/混响：`setup` 下载 MUSAN 噪声与 RIR；ACAV100M 特征（16GB）可选
- 产物：`output/<model_name>/export/*.onnx` → 复制到 `python/models/`

## 验证

### 训练侧

1. 导出 ONNX 的输入形状必须是 `(batch, 16, 96)`、输出 `(batch, 1)`，用 `onnxruntime` 试跑确认
2. 验证集指标：AUT / FPPH / 召回率，记录在案

### 板端

3. 每个词唤醒 10 次，记录成功率与首帧延迟
4. 静音 30 分钟、播放背景对话 30 分钟，各记录误唤醒次数
5. 对话中切换：回复正常、1.5s 后生效、当前会话不被切断
6. 故意把清单某条 `model` 指向不存在的文件，确认启动时跳过它
7. 切换后立即做一次站立/前进，确认运动无异常

### 验收标准

- 主词唤醒成功率 ≥ 90%，首帧延迟 ≤ 1s
- 安静环境误唤醒 ≤ 1 次/小时
- 切换生效 ≤ 3s，无需重启容器
- 切换失败时配置不变，设备仍能被唤醒
- 整机 load 不高于 3.5（4 核）

## 范围决定

- **网页控制台第一期只做接口**，不改 `assets/` 里那套手写 UI（有 Playwright 测试和哈希清单守护）。现有界面已在展示 `wake_phrase`，`region_status()` 返回新词就会自动显示
- 第一个试点词为「你好小鸭」；「守卫鸭」「你好守卫鸭」视试点结果再训

## 已知风险

- Google speech embedding 以英文语料为主，官方文档明确中文精度低于英文
- 短词（3 字）误唤醒率天然偏高
- 若试点不达标，回退方案是 sherpa KWS（设计与实测数据已具备）
