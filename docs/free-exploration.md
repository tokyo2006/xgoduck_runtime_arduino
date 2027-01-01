# 自由探索（P0 基础 + P1 首版）

XGO Duck 在站稳的 `policy` 模式下，用头部 VL53L5CX 8×8 ToF、腿部接触里程计和一个
轻量自主状态机自行走动。实现参照 Pollen Robotics Microduck 0.23.2 的
`autod/src/brain.rs`、`autod/src/obstacle.rs`、`odometry` 与 `kinematics/tof.rs`
（Apache-2.0），几何使用 XGO Duck 自己的 MJCF。

## 使用

1. 确认小鸭已绑好 15 个舵机、完成标定且 ToF 正常；它必须在头部并且镜头朝前。
2. 把本版 `sketch/tof_sensor.h` 随 App 一起编译/上传。ToF 从 5 Hz 提高到 **15 Hz**；
   旧固件仍是 5 Hz，主机端也能工作，但 15 Hz 的快速避障是配合本版固件的。
3. 打开中控 → **行走 / 起身**，站稳。电脑控制页或手机驾驶舱会出现
   **自由探索 / Explore** 开关（也可用语音 MCP 工具 `Duck.SetAutonomy`）。
4. 点击开关或说「小鸭，去自由探索」。它开始向前走，头部保持正中；走约 0.8 m 后停下，
   头部依次左右上下扫视，再用视觉模型描述当前画面、由 LLM 说一句反馈；说完了继续走。
   走路中也会约每 4 秒说一次看到的东西。遇障先停下，原地转向；连续两次转向还堵才侧移一次，避完继续走。
5. 再点一次开关、在驾驶舱按「停止移动」、说「停」或让语音执行任意动作，都会结束探索。

## 安全规则

- 只有 `policy` 模式使能、`recovery.phase == walk`、反馈/IMU/电量正常、站稳且 ToF
  有一帧新鲜数据时才能开始。
- 速度上限 0.10 m/s、角速度上限 0.35 rad/s；**从不发负速度**。手动模式原有的 0.2 m/s
  上限保持不变。实机初测后收紧了这组默认值。
- 身体倾角达到 25°（比控制器的 55° 跌倒判定更早）时立即结束探索并把平衡交回控制器。
- ToF 无数据、数据过期（>1.5 s）、或最近一次观察前转过 0.45 rad / 移动 0.5 m：只准转，不准前进。
- 前方走廊（以喙前 0.18 m 为起点、半宽 0.12 m）内确认的障碍：
  - <0.45 m 时就把 `vx` 设为 0，向更空的一侧原地转约 1.2 s（`Duck.Turn` 同一 yaw 轴，
    `vy=0`），然后停稳 0.5 s。**不再在前进中一边加 wz 偏转**。
  - 6 s 内如果连续两次转向仍未清掉障碍，第三次改成停下侧移：`vx=wz=0`、`vy=±0.12 m/s`，
    持续约 0.45 s，再停稳判断；侧移后重新从转向开始。
  - <0.15 m 记为 `blocked`，否则记为 `reacting`；两者都走上面的停止→避障。
  - 障碍在里程计坐标里记忆 1.5 s；同一帧或相邻帧 8 cm 内的第二点才算确认。
- 原有的 ToF 前向限位（`ForwardAvoidance`）继续在每条前进指令前生效；如果它先拦下，
  探索状态机会把这次当作受阻并转入转向，不会产生持续重试。
- 摇杆/手机驾驶舱/手柄一动：探索**暂停**（不再发指令）。松开后等 1 s，确认重新站稳、
  没有动作、没有按钮输入，才自动接回；任何语音运动/动作、切换模式、坐下、跌倒、
  低电、反馈故障、组件重启会**彻底结束**探索，需要重新开启。
- 探索接管运动（`input_source == autonomy`）时，语音回复附带的 `emotion` 小表情会被跳过。
  否则像 `laughing -> laugh` 这样的回复手势会先抢走控制权，让探索刚启动就因
  “a special action is active” 被安全结束（2027-01-01 实机复现并修复）。
- 关闭时清零前进/转向和头部目标；保留平衡与舵机扭矩。`Duck.Stop` 同样会结束探索。
- XGO 的原地转向比 Microduck 慢，因此纯粹“转向对齐”的时间不计入 8 秒目标耐心；
  对正后仍要正常行走才计时（2027-01-01 修复）。
- 新的探索循环不使用原 `ExploreBrain` 的随机站立小动作（转头张望/伸懒腰/抖毛/打喷嚏/休息）；
  走路时头部固定为 0，只有停下扫视才动头。状态只在 `wander / observe / turn / sidestep / settle`
  之间切换，继续到显式停止或安全保护。
- 首版不含地图、踢球、抚摸、抱起检测、坐姿打盹；也不使用头部 IMU（本次几何用测到的
  颈部/头部关节角 + 躯干重力即可，头部 IMU 的孔位已在 XGO 模型里）。
- 头部张望时 ToF 也会跟着转；障碍投影始终用**实测**头部角度，所以转头不会把旧的
  前方结论当成当前安全。

## 语音反馈（LLM 实时生成）

探索过程会在关键事件请已接入的大模型生成**一句新的、符合当前情境的口语化反馈**，再由语音服务 TTS 播放。不是固定录音；同一种事件每次说的话可以不同。

| 事件 event | 传递给模型的语境 |
| --- | --- |
| `start` | 刚开始自由探索、准备观察四周 |
| `blocked` | 前方约 N 米有障碍，已停下并转向更空侧（带实时距离） |
| `rest` | 有点累、进入休息（带实时能量） |
| `wake` | 休息结束、继续探索 |
| `arrived` | 到达一个目标，寻找下一个地方 |
| `resume` | 手动接管结束，重新开始自主探索 |
| `stop` | 用户要求停止，已停下 |
| `tilt` | 倾角超过安全线，为安全停止 |
| `interrupted` | 其他安全条件触发，已停止 |

实现：

- 设备把 `[explore]` 开头的内部语境发给语音服务，服务端按正常文本对话交给 LLM；没有改服务端。
- 提示词明确要求“第一人称、一句、自然口语化、不超过 30 个汉字 / 18 个英文词，只输出这句话；不调用工具、不提问、不编造传感器信息”。
- 设备的 `voice_chat` 仅对 `[explore]` 前缀上报这段文本；回复播完后不继续监听而是回到待机，避免它听见自己的 TTS 后再次对话。
- 只在语音会话 `idle`、音频空闲且语音服务在线时调用；用户正在聊天或播报时会跳过，避免打断对话。同一时间只允许一个生成请求正在进行。
- `blocked` 至少间隔 12 s、`arrived` 至少间隔 8 s，其余状态各有短间隔，避免 LLM 刷屏。
- 语音服务暂时不可用时尝试本地鸭叫作非语言提示；没有把固定中文录音作为主要反馈。

调试/测试时可调用（`context` 可选）：

```http
POST /api/voice/feedback
X-Duck-Cockpit: 1
Content-Type: application/json

{"event":"blocked","context":{"ahead_m":0.32}}
```

可用 event：`start / blocked / rest / wake / arrived / resume / stop / tilt / interrupted`。

> 2027-01-01 实机确认：机器人重新开机后已部署并验证。`blocked`（前方 0.32 m）得到
> 「前面有东西挡着，我换个方向走。」；`rest`（能量 24%）得到「有点累了，就站这儿歇一会儿，缓缓劲儿。」；
> 从探索启动事件得到「嘎，出去转转啦，看看这边有什么好玩的。」。每次播报后语音状态回到 `idle`（待命），
> 没有继续监听自己的播报。

通过语音说「停下来」时，语音助手应调用 `Duck.Stop`；该工具已把「同时结束自由探索」写入说明，
对应 `start_action` 路径会执行 `autonomy.stop('voice action')`。**这要求语音会话在线、先唤醒并让
语音助手正确识别为停止意图**；语音离线或被禁用时不能保证网络语音能到达机器人。

## API / MCP

```
GET  /api/autonomy          -> {mode, armed, active, suspended, suspended_reason,
                                available, block_reason, state, goal, energy, gate,
                                obstacle, odometry, ...}
POST /api/autonomy          {"mode": "explore" | "off"}
                             header: X-Duck-Cockpit: 1 (same-origin write guard)
POST /api/voice/feedback    {"event": "start"|...}  (debug/test cue)

MCP Duck.SetAutonomy(mode="explore" | "off")
MCP Duck.GetAutonomy()
Duck.GetStatus().autonomy   包含同一份状态
Duck.Stop()                 会结束自由探索
```

`POST /api/autonomy` 只在能真正开始的时候返回 200；否则 400 的 `detail` 是中文原因。
例如 `请先切到「行走 / 起身」模式并站稳，再开启自由探索。`。ToF 后台采样休眠时，第一次点击最多会等约 2 秒唤醒它再开始。
`obstacle.ahead_m / age_s` 在“前方无确认障碍”或“转向/移动后该观察已失效”时为 `null`，不要当成 0。

## 主要文件

| 文件 | 作用 |
| --- | --- |
| `python/duck_kinematics.py` | MJCF 解析、头部/脚部 FK、level-from-gravity、接触里程计 |
| `python/xgoduck_anchors.json` | 从 XGO 脚踝 STL 导出的 12+12 个足底接触候选点 |
| `python/odometry_tracker.py` | 50 Hz 后台里程计和最近 1 s 的 (pose, head, gravity) 历史 |
| `python/tof_geometry.py` | 8×8 测距的地面剔除/障碍点投影、记忆和走廊摘要 |
| `python/explore.py` | 目标选择、新鲜度评分、能量、休息、障碍门控的纯状态机 |
| `python/autonomy.py` | 20 Hz 管理线程、控制权交接、安全启停、与中控/MCP 的接口 |
| `assets/autonomy-ui.js` | 桌面与手机上的探索开关（独立轮询，不发送运动） |

`python/models/xgoduck_robot_walk.xml` 来自
`LuwuDynamics/xgoduck_rl` commit `a4c78aacd5eaa724cf246fe12d24bfe1e837fa50`
（Apache-2.0）。足底候选点由同一仓库的 `left_ankle.stl` / `right_ankle.stl`
在各自的 `left_foot` / `right_foot` site 坐标系中导出；详见
`python/xgoduck_anchors.json` 和 `provenance/xgoduck_model.json`。

## 2026-12-28 实机调试

在 `guardian-duck`（`192.168.50.116`，App 目录 `xgoduck_ai_037`）上部署并做了短时调试：

- ToF 实际帧率约为 **15.4 Hz**（`sample_ms` 每 0.5 s 前进约 520 ms；`seq` 也按此速率增长）。
  旧的 Python 解码器把频率写死为 5 Hz，已更新。重启 MCU 后传感器偶发在启动瞬间还未应答，
  现固件在 `tofTask` 开始时最多重试 2 s；重刷后恢复到 `ranging`。
- 站到 `policy` 时，里程计高度约 **0.136 m**、`anchor_foot`/`samples` 持续更新。实测静止时
  陀螺仍残留约 **-0.6 °/s** 的偏航漂移（相机连续 5 s 画面不动可以确认不是机器人真的在转）。
  `OdometryTracker` 现在只在“零指令且没有 heading-hold 修正”时缓慢学习这个偏航零偏；
  修正后 ~10 s 的静止 Yaw 抖动约在 0.01 rad 内。姿态同时改用积分得到的 heading，
  不再混入倾斜时四元数到欧拉角的附加偏航。
- 短测 2.4 s：`start → look(0.8 s) → wander`，成功进入 `wander` 并收到前方约 0.39 m 的
  `reacting` 门控；下发过 vx=0.09 m/s、wz=-0.37 rad/s 后，通过
  `POST /api/autonomy {mode: off}` 干净停止，`mode` 保持 policy、`input_source` 回到 web。
- 初版默认值（0.16 m/s、0.5 rad/s）下，一次 8 s 运行在约 7.6 s 时跌倒；约 4.4 s 的首次
  较长运行也曾跌倒。管理器每次都因 `recovery` 离开 walk 而结束探索。
- 随后用 `/api/command` 做恒定手动输入对照：0.08 m/s 直走 4 s、原地 0.45 rad/s 转 1.2 s、
  0.08 m/s + 0.2 rad/s 走转 2 s、0.08 m/s 加头部 yaw 0.6 rad 走 2 s、0.12 m/s 直走 2 s
  都没有跌倒（倾角峰值分别约 7.4°、8.4°、7.0°、7.9°、12.5°）。因此不是单个头部转动
  或小角度转向本身导致，修改方向是**收紧默认速度和转向、先原地转向再走、夹紧门控转向、
  走路时降低头部张望幅度**。
- 收紧默认值后：
  - 8 s、20 s、60 s 连续探索均完整跑完未跌倒；能量从 0.85 降到约 0.36–0.40。
  - 60 s 一次走到 x≈1.33 m、y≈0.72 m，多次 `clear → reacting → turn` 门控切换，全程
    未触发 25° 探索倾角保护（8 s 运行中记录到的最大倾角约 14°）。
  - 两次 2 分钟尝试（一次在加入 25° 保护之前）分别约 80 s、55 s 时仍发生跌倒；两次都
    由管理器在 `recovery` 变化时立即结束探索，机器人自动起身恢复。**2 分钟以上连续
    探索仍未通过**。
- 还修复了 `autonomy.status()` 把 `inf` 写进 JSON 导致 `/api/status`/`/api/autonomy` 500 的
  问题（这类请求会挡住 `mode=off` 的返回，必须避免）。

## 2027-01-01 探索循环细化

按用户细化后的行为，AutonomyManager 默认改用 `python/explore_cycle.py` 的 `ExploreCycleBrain`：

- **wander**：头部固定零位（不摇头、不晃脑），0.10 m/s、0.35 rad/s；约每 4 s 发一次 `look`，
  语音端用 `self.camera` 拍当前画面、调 `/mcp/vision/explain` 得到描述，再让 LLM 说一句。
- **observe**：每走 0.8 m（或目标 patience 结束）就停：头部依次左/右/上/下扫视（`SCAN_SEQUENCE`，
  共约 4.8 s），然后以结束时的正前方画面请求视觉反馈。管理器会等语音端的视觉/LLM/TTS 全部结束后
  才恢复 `wander`（`feedback_busy` + `_observe_hold`）。
- **turn / sidestep / settle**：遇障先停；向较空侧原地转 1.2 s，停稳 0.5 s 再判断。
  6 s 内连续两次转向还堵，才停下侧移一次（`vy=±0.12 m/s` 约 0.45 s）；随后再停 0.5 s。
  平时 `vy` 始终是 0。避障后从转向重新开始，不连续快速换动作。
- **持续循环**：去掉了随机 idle/休息和最多 90 s 的 wander bout；只有显式 stop 或安全条件退出。
- 本次 `voice_process` 增加了 `look` / `observe` 两个视觉事件；`autonomy` 增加了
  `feedback_busy`/观察停顿逻辑；`controller` 继续对 `autonomy` 使用和 voice 相同的 twist 平滑。
- 实机验证：`look` 直达视觉后播报「前面有带黄把手的白柜子，还有堆着的纸箱和黑色电子设备。」；
  新避障节奏运行约 11 秒未侧倒（最大倾角 11.4°、最大 roll 9.2°），期间 6 次 turn、
  1 次 sidestep、4 次 settle；最后因 STM32 反馈短暂丢失被安全停机，不是倾角。该次
  未累计到 0.8 m，因此 `observe` 的完整实机链条尚未走到（已单测及状态机单测）。
- 首次部署后服务器未下发 MCP `capabilities.vision`，`voice_process._vision_for_feedback`
  在缺少 URL 时会在提醒服务同一基址的 `/mcp/vision/explain` 上使用服务端已支持的
  `web_test_client` 通道兜底；该视觉端点实测服务端响应约 2.7 s。

## 2027-01-01 探索行为与稳定性修复

- 修复“一直转头不走”：8 秒 `GOAL_PATIENCE_S` 原来把 XGO 很慢的原地对齐时间也算进去，
  常常还没迈步就超时。现在纯转向对齐的时间不计入 8 秒行走耐心，超时也不再误报 `arrived`。
- 排查侧倒时曾把阈值/增益试成上游的 `0.7 rad / 1.2×`，实机转向中滚转变大，后来回退到
  更保守的 `0.35 rad / 0.8×`；最终默认上限为 **0.10 m/s / 0.35 rad/s**。
- 发现语音 `Duck.Turn` 和第 3 轴 `wz` 是同一个 turn 轴（`twist=[0,0,yaw_rate]`），
  voice 输入在 controller 里有 twist 平滑，而 autonomy 原先没有。现在 `autonomy` 也走
  `VOICE_TWIST_KEEP` 同款平滑（`drive_source in ('voice','autonomy')`）。
- 把避障从“边走边加 `wz`（实机上像侧向蹭）”改成：先 `vx=0`，进入原地 `turn` 并锁住方向，
  转完再走。这与语音里的 `Duck.Turn` 使用同一个 yaw 轴；命令中 `vy` 始终 0。
- 实机仍观察到侧倒：恒速手动直走 0.08 m/s 30 秒、原地转头、manual 走+转对照都稳定，
  但自主状态机在多次转向/状态切换后仍会在约 8–20 秒内滚转到 25° 以上并跌倒；
  因此**侧倒问题尚未解决**，不能把连续自主行走列为已验收。

**仍需做**：查清约 1–1.5 分钟后跌倒的原因，并在清理过的平整场地、充足电量、有人看护下做
2–3 分钟连续行走与逐格标定（ToF 上下/左右方向用已知障碍物确认、转向角速度实测、障碍
转向方向实测）。目前已验证短时启动/观察/门控/停止和 60 秒连续行走；没有把 2 分钟连续
自主行走列为已验收。

## 已知边界

- ToF 网格方向按现有 `grid_mm` 的“左上角第一格、行 0 朝上”建模（SparkFun 示例反向
  原始列序）；与相机图像的左右/中心初步一致，但尚未用已知距离的标定物逐格确认。
  如果实机安装方向不同，先对照 `tof_geometry.BEAM_RAW_INDEX` 校正。
- 没有地图、SLAM、头部 IMU；不会识别悬崖/镜子/透明物，也不会主动后退。
  自动探索只适合平整、封闭、低矮无电线的练习场地，且需用户在场。
- `fall_blackbox` 显示过 6.1–7.6 V 的舵机母线电压；低电量或电压跌落会直接影响平衡/步态，
  探索前应先充电并查看实时电压。
