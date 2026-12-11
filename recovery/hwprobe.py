"""從 USB 認硬體：ESP32 在 ROM 下載模式時，直接讀寫暫存器量版本電阻、問 I2C 上有誰。

不寫 flash、不需要板子上有任何韌體，所以空白板和變磚的板子也認得。判斷規則與韌體相同
（src/core/ADC.cpp 的 detectHardwareVersion()、include/Config.h 的 OLED 腳位）：

    GPIO32 有電阻梯  → HW3.x，OLED 在 SDA 16／SCL 27：有 → ES-Pro，沒有 → ES-Net
    GPIO32 沒電阻梯  → OLED 在 SDA 32／SCL 33：有 → ES-Pro（HW2.0），沒有 → ES-Net（HW1.0）

HW3.x 的 GPIO33 是電流放大器的輸出，所以有電阻梯時不碰 32／33。
"""

import struct
from dataclasses import dataclass, field

GPIO, RTCIO, SENS, IOMUX = 0x3FF44000, 0x3FF48400, 0x3FF48800, 0x3FF49000
XTAL32K_PAD, TOUCH_PAD7 = RTCIO + 0x8C, RTCIO + 0xB0
# 有 RTC 功能的腳，上拉要開在 RTCIO，IO_MUX 的上拉對它們無效：腳 →（暫存器, 上拉 bit, 下拉 bit）
RTC_PULL = {27: (TOUCH_PAD7, 27, 28), 32: (XTAL32K_PAD, 22, 23), 33: (XTAL32K_PAD, 27, 28)}
IOMUX_OFF = {16: 0x4C, 21: 0x7C, 22: 0x80, 27: 0x2C, 32: 0x1C, 33: 0x20}

SENSOR_BUS, SENSOR_ADDR, SENSOR_IDS = (21, 22), 0x6A, {0x6B: 'LSM6DSR'}
OLED_BUS_V3, OLED_BUS_V2, OLED_ADDR = (16, 27), (32, 33), 0x3C
DUMMY_ADDR = 0x50  # 板子上沒有的位址；連它都有回應就是匯流排有問題

# 與韌體 HWID_CODES 相同（mV → 版本）
HWID_CODES = ((2185, '3.0'), (1728, '3.1'), (1320, '3.2'), (971, '3.3'), (579, '3.4'), (300, '3.5'))
HWID_SATURATED, HWID_MISSING, HWID_FLOAT_DELTA = 2600, 120, 1500


@dataclass
class Clue:
    """一項判斷依據。ok：True 正常、False 有問題、None 只是資訊"""
    name: str
    detail: str
    ok: bool | None = True


@dataclass
class Hardware:
    model: str | None = None   # 'es-pro'／'es-net'；None = 認不出來
    hw: str = ''               # '3.0'、'2.0'、'1.0'
    sure: bool = False         # 依據齊全，可以不問就照這個型號燒
    hwid_mv: int = 0
    ladder: bool = False
    oled: bool = False
    sensor: str | None = None
    clues: list = field(default_factory=list)


def decide(mv, mv_up, mv_down, oled_v3, oled_v2, sensor_id):
    """把量到的值變成結論。純函式，方便測試。

    oled_*：True 有回應、False 沒回應、None 匯流排不正常（不能判斷）
    """
    r = Hardware(hwid_mv=mv)
    floating = mv_up - mv_down > HWID_FLOAT_DELTA
    unknown = False
    for code, ver in HWID_CODES:
        if not floating and HWID_MISSING < mv < HWID_SATURATED and abs(mv - code) <= 55 + code * 6 // 100:
            r.ladder, r.hw = True, ver
            break

    if r.ladder:
        r.clues.append(Clue('版本電阻', f'{mv} mV → 硬體 {r.hw}'))
        oled = oled_v3
    else:
        unknown = not floating and HWID_MISSING < mv < HWID_SATURATED
        why = '腳位浮接' if floating else '沒有電阻梯'
        r.clues.append(Clue('版本電阻', f'{mv} mV，不在對照表' if unknown else f'{mv} mV，{why} → 硬體 2.0 以前',
                            False if unknown else None))
        oled = oled_v2
        r.hw = '' if unknown else ('2.0' if oled else '1.0')

    r.oled = bool(oled)
    if unknown:
        pass  # 不知道是哪一版板子，也就不知道該看哪一組 OLED 腳位
    elif oled is None:
        r.clues.append(Clue('OLED', '匯流排電位不正常，無法判斷', False))
    else:
        r.model = 'es-pro' if oled else 'es-net'
        r.clues.append(Clue('OLED', '有回應 → ES-Pro' if oled else '沒有回應 → ES-Net', True if oled else None))

    r.sensor = SENSOR_IDS.get(sensor_id)
    if r.sensor:
        r.clues.append(Clue('感測器', r.sensor))
    elif sensor_id is None:
        r.clues.append(Clue('感測器', '沒有回應，可能故障或不是地震儀', False))
    else:
        r.clues.append(Clue('感測器', f'不認得的晶片 0x{sensor_id:02X}', False))

    r.sure = r.model is not None and r.hw != '' and r.sensor is not None
    return r


class _I2C:
    """用暫存器寫入慢慢敲的 I2C 主機（開漏，開內建上拉）。

    ROM 的 WRITE_REG 一次可以帶很多筆，所以不讀資料的動作先排隊，要讀電位時才一起送出去。
    """

    def __init__(self, esp, sda, scl):
        self.esp, self.sda, self.scl, self.queue = esp, sda, scl, []
        for pin in (sda, scl):
            self._release(pin)
            self._w(GPIO + (0x0C if pin < 32 else 0x18), 1 << pin % 32)  # 輸出值 0，只切換輸出開關
            self._w(GPIO + 0x530 + 4 * pin, 0x100)                       # 由 GPIO 暫存器控制
            self._w(IOMUX + IOMUX_OFF[pin], 2 << 12 | 2 << 10 | 1 << 9 | 1 << 8)  # GPIO、輸入開、上拉
            if pin in RTC_PULL:  # 沒接 OLED 的板子線是浮接的，靠內建上拉才讀得到穩定的「沒有回應」
                reg, up, down = RTC_PULL[pin]
                self._w(reg, 1 << up, mask=1 << up | 1 << down)
        self._flush()

    def _w(self, addr, value, delay=0, mask=0xFFFFFFFF):
        self.queue.append(struct.pack('<IIII', addr, value, mask, delay))

    def _flush(self):
        while self.queue:
            chunk, self.queue = b''.join(self.queue[:40]), self.queue[40:]
            self.esp.check_command('probe', self.esp.ESP_CMDS['WRITE_REG'], chunk)

    def _release(self, pin):
        self._w(GPIO + (0x28 if pin < 32 else 0x34), 1 << pin % 32, 5)

    def _low(self, pin):
        self._w(GPIO + (0x24 if pin < 32 else 0x30), 1 << pin % 32, 5)

    def level(self, pin):
        self._flush()
        return self.esp.read_reg(GPIO + (0x3C if pin < 32 else 0x40)) >> pin % 32 & 1

    def _start(self):
        self._release(self.sda), self._release(self.scl), self._low(self.sda), self._low(self.scl)

    def _stop(self):
        self._low(self.sda), self._release(self.scl), self._release(self.sda)
        self._flush()

    def _send(self, byte):
        for i in range(7, -1, -1):
            (self._release if byte >> i & 1 else self._low)(self.sda)
            self._release(self.scl), self._low(self.scl)
        self._release(self.sda), self._release(self.scl)
        ack = not self.level(self.sda)
        self._low(self.scl)
        return ack

    def recover(self):
        """裝置運作中被重開時，OLED 常卡在傳到一半、把 SDA 拉住。推時脈讓它放手，回傳匯流排是否正常"""
        for _ in range(3):
            self._release(self.sda), self._release(self.scl)
            for _ in range(9):
                if self.level(self.sda):
                    break
                self._low(self.scl), self._release(self.scl)
            self._low(self.scl)  # 先拉低：它可能正在回 ACK，時脈高的時候送 STOP 它不會放手
            self._stop()
            if self.level(self.sda) and self.level(self.scl):
                return True
        return False

    def ping(self, addr):
        self._start()
        ack = self._send(addr << 1)
        self._stop()
        return ack

    def read_reg(self, addr, reg):
        self._start()
        if not self._send(addr << 1):
            self._stop()
            return None
        self._send(reg), self._start(), self._send(addr << 1 | 1)
        value = 0
        for _ in range(8):
            self._release(self.sda), self._release(self.scl)
            value = value << 1 | self.level(self.sda)
            self._low(self.scl)
        self._release(self.sda), self._release(self.scl), self._low(self.scl)
        self._stop()
        return value

    def close(self):
        self._release(self.sda), self._release(self.scl)
        self._flush()


def _has(esp, bus, addr):
    i2c = _I2C(esp, *bus)
    try:
        for _ in range(3):  # 「沒有回應」會變成 ES-Net 的結論，所以多問幾次才算數
            if not i2c.recover() or i2c.ping(DUMMY_ADDR):
                return None
            if i2c.ping(addr):
                return True
        return False
    finally:
        i2c.close()


class _HwidAdc:
    """GPIO32 = ADC1 通道 4，12 dB，與韌體同一套 eFuse 校正（esp_adc 的 line fitting）"""

    CH = 4

    def __init__(self, esp):
        self.esp = esp
        trim = esp.read_efuse(4) >> 8 & 0x1F
        self.vref = 1100 + 7 * (-(trim & 0xF) if trim & 0x10 else trim)
        esp.write_reg(SENS + 0x0C, 3 << 18 | 2 << 16, 3 << 18 | 3 << 16)  # SAR 供電開、放大器關
        esp.write_reg(SENS, 1 << 28 | 3 << 16 | 9 << 8 | 2, 1 << 28 | 1 << 27 | 3 << 16 | 0xFFFF)
        esp.write_reg(SENS + 0x2C, 3, 3)                                   # 12 bit
        esp.write_reg(SENS + 0x34, 3 << 2 * self.CH, 3 << 2 * self.CH)     # 12 dB

    def _once(self):
        base = 1 << 31 | 1 << 19 + self.CH | 1 << 18
        self.esp.write_reg(SENS + 0x54, base)
        self.esp.write_reg(SENS + 0x54, base | 1 << 17)
        for _ in range(20):
            v = self.esp.read_reg(SENS + 0x54)
            if v >> 16 & 1:
                return v & 0xFFF
        return 0

    def read_mv(self, n, up=False, down=False):
        # 切到類比、關數位輸入，上拉（bit 22）／下拉（bit 23）照參數
        self.esp.write_reg(XTAL32K_PAD, 1 << 17 | up << 22 | down << 23,
                           1 << 17 | 3 << 9 | 1 << 5 | 1 << 22 | 1 << 23 | 1 << 24 | 1 << 19)
        raws = sorted(self._once() for _ in range(n))[1:-1]
        raw = sum(raws) / len(raws)
        return round((self.vref * 196602 // 4096 * raw + 32768) / 65536 + 142)

    def close(self):
        self.esp.write_reg(XTAL32K_PAD, 0, 1 << 17 | 1 << 22 | 1 << 23)  # 還給數位
        self.esp.write_reg(SENS + 0x54, 0)


def probe(esp):
    """esp：已連上 ROM（還沒載入 stub）的 esptool loader"""
    adc = _HwidAdc(esp)
    mv = adc.read_mv(10)
    up, down = adc.read_mv(5, up=True), adc.read_mv(5, down=True)
    adc.close()

    bus = _I2C(esp, *SENSOR_BUS)
    sensor = None
    for _ in range(3):
        if sensor is None and bus.recover():
            sensor = bus.read_reg(SENSOR_ADDR, 0x0F)
    bus.close()

    ladder = decide(mv, up, down, False, False, None).ladder
    return decide(mv, up, down,
                  _has(esp, OLED_BUS_V3, OLED_ADDR) if ladder else None,
                  None if ladder else _has(esp, OLED_BUS_V2, OLED_ADDR),
                  sensor)
