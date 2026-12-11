import pytest

from recovery.hwprobe import decide

IMU = 0x6B


@pytest.mark.parametrize('args, model, hw, sure', [
    ((2228, 2367, 1975, True, None, IMU), 'es-pro', '3.0', True),     # 實測的 HW3.0 ES-Pro
    ((2228, 2367, 1975, False, None, IMU), 'es-net', '3.0', True),
    ((3300, 3300, 3290, None, True, IMU), 'es-pro', '2.0', True),     # GPIO32 是 OLED 的 SDA，有上拉
    ((250, 3100, 20, None, False, IMU), 'es-net', '1.0', True),       # 浮接的腳，不能當成 3.5
    ((1728, 1800, 1650, True, None, IMU), 'es-pro', '3.1', True),
    ((2228, 2367, 1975, None, None, IMU), None, '3.0', False),        # OLED 匯流排卡住：不猜
    ((2228, 2367, 1975, True, None, None), 'es-pro', '3.0', False),   # 感測器沒回應
    ((2228, 2367, 1975, True, None, 0x33), 'es-pro', '3.0', False),   # 別的晶片
    ((2450, 2500, 2400, None, True, IMU), None, '', False),           # 不在對照表：不猜
])
def test_decide(args, model, hw, sure):
    r = decide(*args)
    assert (r.model, r.hw, r.sure) == (model, hw, sure)
