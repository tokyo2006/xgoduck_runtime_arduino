"""2S 电池电压 → 粗略百分比（只做展示，不参与保护判断）。"""
import math

# 2S Li-ion：8.4V 满、6.2V 视为空；保护阈值在 controller 里（6.6V 停、6.9V 提醒）。
_CURVE = ((8.40, 100), (8.20, 90), (8.00, 80), (7.80, 70), (7.60, 60),
          (7.40, 50), (7.20, 40), (7.00, 30), (6.80, 20), (6.60, 10), (6.20, 0))


def battery_percent(voltage_v):
    """线性插值；电压无效返回 None，超出曲线两端直接钳制。"""
    if isinstance(voltage_v, bool) or not isinstance(voltage_v, (int, float)):
        return None
    if not math.isfinite(voltage_v):
        return None
    if voltage_v >= _CURVE[0][0]:
        return 100
    if voltage_v <= _CURVE[-1][0]:
        return 0
    for (hi_v, hi_p), (lo_v, lo_p) in zip(_CURVE, _CURVE[1:]):
        if lo_v <= voltage_v <= hi_v:
            return round(lo_p + (voltage_v - lo_v) / (hi_v - lo_v) * (hi_p - lo_p))
    return None
