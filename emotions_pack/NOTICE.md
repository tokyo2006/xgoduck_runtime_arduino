# MicroDuck emotions — attribution

`manifest.json`, `keyframes/*.json` and `sounds/*.wav` in this directory come
from the XGO-Duck adaptation **`xgoduck-microduck-emotions`**
(<https://github.com/mmluankoko/xgoduck-microduck-emotions>), which in turn
derives the keyframe prototypes and stock synthesised duck sounds from
**`pollen-robotics/microduck_emotions`** (<https://github.com/pollen-robotics/microduck_emotions>),
licensed under the **Apache License 2.0** (see `LICENSE`).

The three `play_dead_*` variants use the runtime-side fall staging added in
this repository (`python/controller.py`) and the tested leg-push parameters
documented in the upstream pack (`push_knee_deg = 45.0`, push window 0.70 s).

Motion timing, mouth mapping and safety gating are our own integration on top
of the official `xgoduck_runtime_arduino` firmware.
