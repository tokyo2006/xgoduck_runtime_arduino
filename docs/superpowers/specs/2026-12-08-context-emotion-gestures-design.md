# 对话情绪手势（Context emotion gestures）设计

日期：2026-12-08
状态：已由用户确认
上游素材：`emotions_pack/`（MicroDuck emotions，Apache-2.0）

## 目标

小鸭在对话中根据回复语境**自动**做对应表情动作：复用扩展包里已有的头颈关键帧，
**只做动作、不出声**，不抢 TTS 的嘴部对口型，也不需要模型额外调用工具。

## 现状（调研结论）

- `xiaozhi-server` 已经在每条回复的第一个文本片段里解析 emoji，并向设备发送
  `{"type":"llm","emotion":"happy","text":"🙂"}`（`core/utils/textUtils.py:get_emotion`）。
  每条回复最多一次，受 `features.emoji`（默认开）控制。
- 板端 SDK 收到 `llm` 消息后只调用 `emotion_callback`（`application.py:881-885`），
  我们此前没有设置这个回调。
- 我们已经把 16 项情绪动作接进控制器（`_active_emotion` 时间轴），目前只支持
  “完整模式”：播放鸭叫 WAV、驱动嘴部、被 TTS 抢占。

## 方案（A 扩展）

1. 设备端拦截 `llm` 消息里的 `emotion`，经内部 IPC 交给运动进程。
2. 控制器新增**静音手势模式**：只采样并下发头颈关键帧，播 WAV 与嘴部都不参与，
   因此可以和 TTS 并行；TTS 继续用 `self.mouth`。
3. 服务器情绪词映射到扩展包动作（见下表），每条回复最多一个、冷却 5 秒。
4. 服务端只改智能体提示词：要求每条回复开头一个贴合语气的 emoji。

### 情绪映射

| 服务器 emotion | 动作 |
|---|---|
| happy | yes_fast |
| laughing / funny | laugh |
| sad / crying | sad |
| angry | angry |
| surprised / shocked | mmh |
| thinking / confused | curious |
| confident | defiant |
| silly / winking | mock |
| loving / kissy / embarrassed | yes |
| neutral / relaxed / sleepy / cool / delicious / listen | 不动作 |

### 约束

- 正在播放任何表情（含用户点名的 `PlayEmotion`）、正在抓取/翻滚/踢球、
  摔倒恢复、低电压、滑行模式、标定模式：直接跳过。
- 同一时间只有一个手势；两条回复间隔 < 5 秒不重复触发。
- 手势只改变头颈目标，不改 `mouth`；结束时不清零嘴巴。
- 站立、坐姿都可以做；坐姿只要求倾角 < `Recovery.FALL_DEG`。
- 用户点名「做个生气的表情」仍走 `PlayEmotion`（出声、完整动作），优先于手势。

### 非目标

- 不改造服务器代码或镜像；不新增 MCP 工具。
- 不做语音情绪识别（ASR 情绪）。
- 手势不出声。

## 影响范围

| 文件 | 改动 |
|---|---|
| `python/custom_emotions.py` | `active_status()` 暴露 `silent` |
| `python/controller.py` | 映射表、`start_custom_emotion(silent=)`、`react_emotion()`、静音采样/掩码/就绪判断 |
| `python/motion_access.py` | `react_emotion()` 忙时跳过 |
| `python/main.py` | 内部 IPC `POST /emotion/reaction` |
| `python/voice_process.py` | `Runtime.react_emotion()` 调 IPC（线程内，避免卡事件循环） |
| `python/voice_application.py` | `_on_incoming_json()` 拦截 `type=llm` 的 emotion |
| `tests/test_emotion_reaction.py` | 映射、静默采样、冷却、跳过规则 |
| `provenance/*` | 新守卫 + 哈希 |
| 服务端数据库 | `duck` 智能体提示词追加一行 emoji 要求（先备份） |

不涉及 sketch，不需要重新烧录固件；重启 App 生效。
