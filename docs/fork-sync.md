# 上游同步策略（Fork Sync）

本仓库是从上游 `LuwuDynamics/xgoduck_runtime_arduino` 的快照导入的，**与上游没有共同 git 历史**，
所以不能用普通 `git merge`；而直接拷贝上游文件会覆盖我们自己的产品级修改。

2026-11-26 同步 0.3.7 时就出过三次事故：

| 被覆盖的东西 | 后果 |
|---|---|
| `voice_application.py` 写死 `wake-duck.wav` | 唤醒音从双声鸭叫变回项目自带的假鸭叫 |
| `mqtt_udp_protocol.py` 的 TLS 判断 | 1883 端口也强制 TLS，网关拒绝握手，鸭子连不上服务器 |
| `send_abort_speaking` 丢了 `return` | 唤醒打断后永远回 idle，音乐停了但无法继续对话 |

所以同步必须走下面三道闸，缺一不可。

## 三道闸

1. **三向合并（基线 = 上游树）**
   `provenance/upstream-sync.json` 记录上次同步到的上游 commit。
   下一次合并时：base = 该 commit 的上游树，ours = 我们当前工作区，theirs = 新上游。
   只有双方都改过的文件才会产生冲突，我们没碰过的文件直接取上游。

2. **功能守卫（fork guards）**
   `provenance/fork-guards.json` 把每个自定义功能写成一条可检查的断言（文件存在 / 包含关键标记）。
   `tools/check-fork-guards.py` 全量检查，缺任何一条就失败，阻止"静默覆盖"。

3. **测试 + 实机冒烟**
   仓库测试全绿只代表代码没崩；唤醒、播放、动作必须上板验证。

## 板端同步流程

```bash
cd ~/project/xgoduck_runtime_arduino
python3 tools/sync-upstream.py                 # 1. 只报告差异，不改文件
python3 tools/sync-upstream.py --apply         # 2. 应用 + 自动跑守卫和测试
# 如有冲突：文件里会有 <<<<<<< 标记，逐个解决后重跑守卫
python3 tools/sync-upstream.py --apply         # 3. 重复直到 0 冲突
# 全部通过后记录新基线
python3 tools/sync-upstream.py --apply --accept
git add -A && git commit -m "chore: sync upstream <commit>"
```

脚本参数：

| 参数 | 作用 |
|---|---|
| `--commit <sha>` | 同步到指定上游 commit（而不是分支最新） |
| `--skip-tests` | 跳过 pytest（不建议） |
| `--accept` | 守卫和测试都通过后，更新 `provenance/upstream-sync.json` |

## 服务端同步流程

服务端仓库 `xiaozhi-esp32-server` 与上游 `xinnan-tech` **有共同历史**，用普通合并即可：

```bash
cd ~/project/xiaozhi-esp32-server
git fetch origin
git merge origin/main          # 正常解决冲突
python3 tools/check-fork-guards.py
python3 -m pytest -q main/xiaozhi-server/tests 2>/dev/null || true
```

服务端守卫清单在 `provenance/fork-guards.json`（13 条：点播插件、响度归一化、
播放期上行丢弃、控制台缓存失效、本地配置合并补丁、火山 API Key、讯飞流式识别…）。

## 怎么新增一条守卫

任何"上游没有、但我们必须保留"的逻辑，都应该同时做两件事：

1. 写进 `provenance/fork-guards.json`：

```json
{
  "name": "wake-feed-gain",
  "file": "python/voice_application.py",
  "contains": ["target = 2000.0", "_gain_wrapped"],
  "reason": "USB 麦克风电平只有 ~200，上游没有增益"
}
```

2. 尽量在 `tests/` 里补一个能验证行为的用例（比 grep 更强，但 grep 能防"整段被替换"）。

守卫标记要选**稳定**的字符串（函数名、常量名、关键注释），不要选一整行会被上游改格式的代码。

## 同步后的实机冒烟清单

上板部署后逐项确认，任何一项失败都视为同步失败：

| 项 | 检查方式 |
|---|---|
| 唤醒 | 空闲喊一次「小鸭小鸭」，听到**双声鸭叫**并进入对话 |
| 唤醒分 | 日志 `检测到唤醒词! 置信度=` ≥ 0.2（正常应 0.3~0.9） |
| 播放打断 | 放歌后喊唤醒词，音乐停止且进入 `listening`，能继续对话 |
| 不自问自答 | 播放期间服务端 ASR 不应出现歌词文本 |
| 长音频 | 歌曲不会在 3 分钟被切断 |
| 桥接 | `/api/status` 里 `bridge_baud=2000000`、`feedback_hz≈100` |
| 语音 | `/api/voice/status` 里 `audio_ready=true`、`bound=true` |
| ToF | `/api/tof/status` 里 `state=ranging`、`fresh=true` |
| 动作 | 站/坐/走各一次（卸力状态下先确认） |

## 回退

板端：

```bash
arduino-app-cli app stop user:xgoduck_ai_037
cd ~/ArduinoApps/xgoduck_ai_035 && sudo bash tools/router-2m.sh
arduino-app-cli app start "$PWD"
```

服务端：镜像回退到上一个 `xiaozhi-server-persona:*` tag 即可，配置在 `data/.config.yaml`。

## 0.3.10 之后由上游取代的补丁

0.3.10 重写了语音栈（纯 C NEON INT8 唤醒引擎、DTLN-AEC、360ms 预缓冲、15s 播报看门狗），
以下我们自己的补丁已被上游实现取代并从守卫清单移除：

| 被取代的补丁 | 上游替代 |
|---|---|
| 增量 mel（省 CPU） | 新引擎自带 80ms 增量 FFT，单窗 ~20ms |
| 疑似唤醒闪避 + 音乐模式 | DTLN-AEC + 原始近端喂流（打断更稳） |
| 播报看门狗 1800s 上限 | `speaking_no_audio_timeout_s`（15s 无音频，不影响长音频） |
| 音量 duck（混音器临时压低） | 不再需要 |

仍然保留的 fork 功能：固定鸭叫唤醒音、唤醒增益（待 0.3.10 实机验证是否仍需要）、
MQTT 明文 1883、IoT 描述符关闭、提醒轮询、ToF fail-closed、vision-tracker、时区。


## 情绪表情扩展（`microduck_emotions`，2026-12-08 接入）

来源：<https://github.com/mmluankoko/xgoduck-microduck-emotions>（Apache-2.0，
素材源自 `pollen-robotics/microduck_emotions`）。这不是上游 Runtime 的文件，
所有相关文件都属于本仓库的 fork 部分，同步上游时必须保留：

| 文件 | 说明 |
|---|---|
| `python/custom_emotions.py` | 纯标准库清单解析、关键帧插值、WAV 校验（新增） |
| `emotions_pack/` | 16 项情绪（manifest + 16 keyframes + 19 WAV），部署到板端 `data/custom_emotions/` |
| `python/duck_sound.py` | `play_local_pcm` / `_enqueue_long_pcm_atomic`：长 PCM 原子入队、TTS 抢占 |
| `python/voice_process.py` | `/play-wav`、`/stop-wav` IPC；Codec 在线走语音通道，离线回退 `aplay`；`instance_id` 防旧请求复活 |
| `python/controller.py` | 情绪时间轴、运行时安全复核、`status()` 字段、三版装死倒地/回正 |
| `python/motion_access.py` | `custom_emotion` 语音动作、网页按钮序号防乱序、摇杆抢占 |
| `python/main.py` | `/api/emotions`、`/api/emotion`、`/api/emotions/reload`、语音 IPC 桥接 |
| `python/duck_thing.py` | MCP `PlayEmotion`（装死变体不在语音工具里暴露） |
| `assets/index.html` / `assets/app.js` | 控制页「情绪表情（原厂音色）」卡片 |

**行为要点**

- 站立表情要求 `policy` 模式、腿+头（+嘴）舵机反馈齐全、站稳 ≥1 秒；坐姿表情
  `devastated` 会自动先坐下，播完保持坐姿。
- 网页按钮带 `client_id + seq` 序号，迟到的旧请求不会复活已停止的表情。
- 推摇杆、语音动作、坐下/起立、踢球、翻滚、摔倒、低电压都会立即打断表情。
- 三版装死只允许网页手动触发；`play_dead_v1` 结束保持卸力，`v2` 两版确认仰躺
  稳定后回默认关节角。测试必须在软垫上进行。
- 音画对齐可在板端 `data/custom_emotions/manifest.json` 调
  `codec_motion_delay_ms`（默认 500 ms）/ `offline_motion_delay_ms`（默认 80 ms），
  卸力后 `POST /api/emotions/reload` 热重载。

**校验**：`python3 -m pytest -q tests/test_custom_emotions.py`（16 项、0 错误、
13 项语音可用、WAV 全部可解码）；`provenance/fork-guards.json` 新增 10 条守卫。

## 对话情绪手势（2026-12-08 追加）

在情绪扩展之上新增“按语境自动做表情”，复用扩展包的头颈关键帧，**只动头、不出声**：

- 触发：服务器 `xiaozhi-server` 每条回复会发送一次
  `{"type":"llm","emotion":"happy"}`（由回复开头的 emoji 解析）。
  `voice_application._on_incoming_json` 只认这类消息（`listen/thinking/neutral`
  状态切换也会带 emotion，不能触发）。
- 链路：语音进程 → 内部 IPC `POST /emotion/reaction` → `MotionAccess.react_emotion`
  → `Controller.react_emotion`（映射表 `REACTION_EMOTIONS`，冷却 `REACTION_COOLDOWN_S=5`）。
- 静音模式：`start_custom_emotion(name, silent=True)` 不播 WAV、不写 `self.mouth`，
  因此可以和 TTS 对口型并行；结束也不清嘴。坐姿可用，站立时仍需站稳 1 秒。
- 共存：手势不阻塞语音动作（收到 move/stand 等会先停手势）；摇杆/网页动作/摔倒/
  低电压/滑行模式照常打断；用户点名 `PlayEmotion` 仍是出声完整版，优先于手势。
- 服务端只改智能体提示词（要求每条回复开头一个贴合语气的 emoji），不改代码/镜像。
- 守卫：`context-emotion-hook`、`context-emotion-route`、`context-emotion-silent`、
  `context-emotion-coexist`。
