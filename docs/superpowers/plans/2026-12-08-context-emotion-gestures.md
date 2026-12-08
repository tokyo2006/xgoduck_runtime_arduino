# Context Emotion Gestures Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让小鸭在对话中根据服务器下发的回复情绪自动做头颈手势（静音、不抢嘴）。

**Architecture:** 服务器已有的 `llm.emotion` → 语音进程 `_on_incoming_json` → 内部 IPC `/emotion/reaction` → `MotionAccess.react_emotion` → 控制器复用情绪时间轴，新增 `silent=True` 模式（只采样头颈，不播 WAV、不写 `mouth`）。

**Tech Stack:** Python 3.13 标准库、现有 FastAPI/Arduino App 进程、pytest。

**Spec:** `docs/superpowers/specs/2026-12-08-context-emotion-gestures-design.md`

## Global Constraints

- 手势不出声、不写 `self.mouth`；TTS 对口型优先。
- 每条回复最多 1 个手势，冷却 `REACTION_COOLDOWN_S = 5.0`。
- 装死变体（`has_fall_stages`）与坐姿表情（`spec.sit`）不参与手势映射。
- 不修改 `sketch/`；服务端不改代码/镜像，只改 `ai_agent.system_prompt`。
- 现有相机、行走、音乐、表情功能不能被覆盖。

## Review Focus

- 服务器在同一轮里会先发 `listen/thinking/neutral` 状态情绪，只认 `type=llm` 才能避免每轮开头误触发。
- TTS 播放中手势必须与 `speech_mouth` 共存（34 号嘴仍由 TTS 驱动）。
- 手势未结束时收到新回复：必须跳过而不是重启，避免抖动。
- 手势结束或被打断时不能把嘴归零（会造成 TTS 一帧闭嘴）。
- 坐姿时手势只要求倾角阈值，不能误触发坐站动作。

---

### Task 1: 静音手势模式（控制器）

**Files:**
- Modify: `python/controller.py`
- Modify: `python/custom_emotions.py`
- Test: `tests/test_emotion_reaction.py`

**Interfaces:**
- Produces:
  - `REACTION_EMOTIONS: dict[str, str]`（服务器情绪 → 包内表情名）
  - `Controller.REACTION_COOLDOWN_S = 5.0`
  - `Controller.start_custom_emotion(name, *, silent=False) -> dict`
  - `Controller.react_emotion(name) -> dict`（`{'ok': bool, 'reason': str|None}`）
  - `Controller._emotion_required_mask(spec=None, silent=False) -> int`
  - `Controller._emotion_ready_locked(now, spec=None, silent=False) -> (bool, str)`

- [ ] **Step 1: 写失败测试**

```python
# tests/test_emotion_reaction.py
class ReactionGestureTest(BaselineTest):
    def test_happy_gesture_is_silent_and_keeps_mouth(self):
        ...  # 见 Task 3 的断言
```

- [ ] **Step 2: 运行确认失败**

Run: `python3 -m pytest -q tests/test_emotion_reaction.py`
Expected: FAIL（`start_custom_emotion` 不接受 `silent`）

- [ ] **Step 3: 实现**

- `REACTION_EMOTIONS` 常量 + `REACTION_COOLDOWN_S`。
- `start_custom_emotion(name, *, silent=False)`：
  - `silent` 时拒绝 `spec.sit` 与 `has_fall_stages`；
  - 不调用 `_schedule_emotion_sound`，直接 `motion_start_at = now`；
  - `em['silent'] = True`，`em['sound'] = None`。
- `_emotion_required_mask(spec, silent)`：`silent` 时不含 34 号嘴。
- `_emotion_runtime_ok_locked`：`silent` 时允许 `sitstand_phase in ('idle','sit')`，
  坐姿用 `Recovery.FALL_DEG`，且不要求 `_emotion_upright_stable`。
- `_sample_active_emotion_locked`：`silent` 时 `self.head = head`，返回
  `(head, self.mouth)`，不写 `self.mouth`。
- `_stop_custom_emotion_locked(..., reset_mouth=True)`：`silent` 结束传 `False`。
- `_emotion_ready_locked(now, spec=None, silent=False)` 同上放宽。
- `react_emotion(name)`：已激活/冷却/忙 → `{'ok': False, 'reason': ...}`；
  否则 `start_custom_emotion(name, silent=True)` 并记录 `_last_reaction_at`。
- `custom_emotions.active_status()` 输出 `silent` 字段。

- [ ] **Step 4: 运行测试**

Run: `python3 -m pytest -q tests/test_emotion_reaction.py tests/test_voice_motion.py`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add python/controller.py python/custom_emotions.py tests/test_emotion_reaction.py
git commit -m "feat(emotions): silent head-gesture mode for conversational reactions"
```

---

### Task 2: 触发链路（IPC → 语音进程）

**Files:**
- Modify: `python/motion_access.py`（`react_emotion`）
- Modify: `python/main.py`（`POST /emotion/reaction`）
- Modify: `python/voice_process.py`（`Runtime.react_emotion`）
- Modify: `python/voice_application.py`（`_on_incoming_json`）

**Interfaces:**
- Consumes: `Controller.react_emotion(name)`（Task 1）
- Produces: `MotionAccess.react_emotion(name) -> dict`；IPC 路由 `/emotion/reaction`

- [ ] **Step 1: 写失败测试**（`tests/test_emotion_reaction.py` 增加）

```python
def test_ipc_route_requires_a_known_name(self):
    ...
def test_llm_message_triggers_one_reaction(self):
    ...  # 用假 runtime 断言调用一次、stt 不触发
```

- [ ] **Step 2: 运行确认失败**

- [ ] **Step 3: 实现**

- `MotionAccess.react_emotion`：持锁；`self._action_running() or self.pending` → 跳过；
  调 `controller.react_emotion(name)`。
- `main.py` `voice_dispatch`：`POST /emotion/reaction` 校验 `body['name']` 为字符串后调用。
- `Runtime.react_emotion(emotion)`：`REACTION_EMOTIONS` 映射（由 voice 进程从
  `controller` 导入常量？不导入，改为在 IPC 端映射：voice 只发送服务器情绪词，
  映射放在控制器 `react_emotion`，保持单一来源）。→ 语音进程只发原始 emotion 字符串。
- `voice_process.py`：`request(motion_port, token, '/emotion/reaction', {'emotion': emotion}, timeout=1.5)`，
  放在 daemon 线程。
- `voice_application._on_incoming_json`：`data.get('type') == 'llm' and data.get('emotion')`
  → `runtime.react_emotion(data['emotion'])`。

- [ ] **Step 4: 运行测试**，`python3 -m py_compile` 全部通过。

- [ ] **Step 5: 提交**

```bash
git commit -m "feat(emotions): react to server reply emotion over internal IPC"
```

---

### Task 3: 映射、冷却与跳过规则测试

**Files:**
- Test: `tests/test_emotion_reaction.py`

- [ ] **Step 1: 断言**

- `REACTION_EMOTIONS['happy'] == 'yes_fast'`；所有值都在 `emotions_pack` 里且非 sit/fall。
- 未映射词（`neutral`、`listen`、`unknown`）返回 `{'ok': False}`。
- 同一手势 5 秒内第二次触发被冷却拒绝。
- `_active_emotion` 非空时 `react_emotion` 拒绝。
- 静音手势采样后 `c.mouth` 保持 TTS 设置值。
- 收尾后 `head` 归零、`mouth` 不变。

- [ ] **Step 2: 运行** `python3 -m pytest -q tests/test_emotion_reaction.py` → PASS
- [ ] **Step 3: 提交**

---

### Task 4: 守卫、哈希、文档与服务端提示词

**Files:**
- Modify: `provenance/fork-guards.json`（2 条：reaction IPC、silent gesture）
- Modify: `provenance/motion.json`（刷新哈希）
- Modify: `docs/fork-sync.md`
- 服务端：`ai_agent.system_prompt` 追加 emoji 要求（先 `select` 备份）

- [ ] **Step 1: 更新守卫与哈希，`tools/check-fork-guards.py` 全绿**
- [ ] **Step 2: 全量测试** `python3 -m pytest -q tests --ignore=...` → 全过
- [ ] **Step 3: 修改数据库提示词并回读确认**
- [ ] **Step 4: 提交并推送 `tokyo2006/xgoduck_runtime_arduino`**

---

### Task 5: 部署与实机验证

- [ ] 板端 App 卸力后同步 5 个 python 文件并重启
- [ ] 只读验收：`/api/status` 正常、`/api/emotions` 16 项
- [ ] 实机：喊醒 → 问一个开心的问题 → 看 `[custom-emotions] reaction happy -> yes_fast` 与头部动作
- [ ] 实机：问一个难过的问题 → `sad`；连续两轮间隔 <5s → 第二轮跳过
- [ ] 记录回滚命令
