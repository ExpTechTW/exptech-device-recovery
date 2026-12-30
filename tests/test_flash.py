import os

import pytest

import fake
from conftest import ROOT
from recovery import catalog, device, image


@pytest.fixture
def rig(monkeypatch, tmp_path, cat):
    monkeypatch.setattr(device, 'backup_dir', lambda: tmp_path)

    def make(board):
        fake.install(monkeypatch, board)
        s = device.Session('/dev/fake')
        monkeypatch.setattr(device.os.path, 'exists', lambda p: True)
        s.open(), s.probe(), s.read_state(cat)
        return s
    return make


def test_ab_update_keeps_old_system_and_settings(rig, fw):
    old, new = fw('es-pro', '26w46a'), fw('es-pro', '26w49a')
    board = fake.Board().load(old)
    board.flash[0x9000:0x9010] = b'wifi and keys!!!'
    s = rig(board)
    assert s.state.active.title == 'ES-Pro 26w46a' and board.boot_slot() == 0
    plan = s.plan(new)
    assert plan.ab and not plan.blocked and not plan.warned and plan.target == 1
    s.flash(plan)
    assert board.boot_slot() == 1
    assert board.flash[0x1F0000:0x1F0000 + new.app.size] == new.app.data
    assert board.flash[0x10000:0x10000 + old.app.size] == old.app.data
    assert board.flash[0x9000:0x9010] == b'wifi and keys!!!'
    assert all(a >= 0xE000 for a, _ in board.writes)  # 沒碰開機程式、分割表、設定


def test_wrong_model_is_blocked(rig, fw):
    s = rig(fake.Board().load(fw('es-pro', '26w46a')))
    plan = s.plan(fw('es-net', '26w49a'))
    assert plan.blocked
    with pytest.raises(device.DeviceError):
        s.flash(plan)


def test_manual_model_still_warns(rig, fw):
    s = rig(fake.Board().load(fw('es-pro', '26w46a')))
    plan = s.plan(fw('es-net', '26w49a'), model='es-net')
    assert plan.warned and not plan.blocked


def test_dead_oled_is_flagged(rig, fw):
    """OLED 壞掉的 ES-Pro 看起來像 ES-Net，但裡面裝的是 ES-Pro"""
    s = rig(fake.Board(fake.net()).load(fw('es-pro', '26w46a')))
    plan = s.plan(fw('es-net', '26w49a'))
    assert plan.warned and 'OLED' in plan.checks[0].detail


def test_unknown_model_is_blocked(rig, fw):
    board = fake.Board(fake.hwprobe.decide(2228, 2367, 1975, None, None, 0x6B)).load(fw('es-pro', '26w46a'))
    assert rig(board).plan(fw('es-pro', '26w49a')).blocked


def test_downgrade_warns(rig, fw):
    assert rig(fake.Board().load(fw('es-pro', '26w49a'))).plan(fw('es-pro', '26w15a')).warned


def test_blank_board_gets_everything(rig, fw):
    board = fake.Board()
    s = rig(board)
    plan = s.plan(fw('es-pro', '26w49a'))
    assert not plan.ab and not plan.blocked
    s.flash(plan)
    assert board.boot_slot() == 0
    s = rig(board)
    assert s.state.active.title == 'ES-Pro 26w49a' and s.state.bootloader_ok


def test_broken_bootloader_is_rewritten(rig, fw):
    board = fake.Board().load(fw('es-pro', '26w46a'))
    board.flash[0x2000] ^= 0xFF
    s = rig(board)
    plan = s.plan(fw('es-pro', '26w49a'))
    assert not plan.ab
    s.flash(plan)
    assert rig(board).state.bootloader_ok


@pytest.mark.parametrize('cut', [0, 1, 4096, 700000])
def test_power_cut_leaves_the_old_system_bootable(rig, fw, cut):
    board = fake.Board().load(fw('es-pro', '26w46a'))
    s = rig(board)
    board.power_cut = cut
    with pytest.raises(KeyboardInterrupt):
        s.flash(s.plan(fw('es-pro', '26w49a')))
    assert board.boot_slot() == 0
    board.power_cut = None  # 再燒一次就好
    s = rig(board)
    s.flash(s.plan(fw('es-pro', '26w49a')))
    assert board.boot_slot() == 1


def test_power_cut_while_switching(rig, fw):
    board = fake.Board().load(fw('es-pro', '26w46a'))
    s = rig(board)
    plan = s.plan(fw('es-pro', '26w49a'))
    s._write(0, plan.steps[0], lambda *a: None)
    ota = plan.steps[1].addr
    board.flash[ota:ota + 4096] = b'\xFF' * 4096  # 抹掉還沒寫就斷電
    assert board.boot_slot() == 0


def test_bad_cable_slows_down_and_succeeds(rig, fw):
    board = fake.Board().load(fw('es-pro', '26w46a'))
    s = rig(board)
    board.fail_writes = 2
    s.flash(s.plan(fw('es-pro', '26w49a')))
    assert s.esp._port.baudrate < 921600 and board.boot_slot() == 1


def test_cable_dead_reports_and_old_system_survives(rig, fw):
    board = fake.Board().load(fw('es-pro', '26w46a'))
    s = rig(board)
    board.fail_writes = 99
    with pytest.raises(device.DeviceError, match='連線中斷'):
        s.flash(s.plan(fw('es-pro', '26w49a')))
    assert board.boot_slot() == 0


def test_roll_back(rig, fw):
    board = fake.Board().load(fw('es-pro', '26w46a'))
    s = rig(board)
    plan = s.plan(fw('es-pro', '26w49a'))
    s.flash(plan)
    assert board.boot_slot() == 1
    board.boots = False
    assert s.boot('es-pro', '26w49a').ok is False
    assert s.roll_back(plan.previous) and board.boot_slot() == 0


def test_same_content_is_skipped(rig, fw):
    board = fake.Board().load(fw('es-pro', '26w46a')).load(fw('es-pro', '26w49a'), 1)
    s = rig(board)
    s.flash(s.plan(fw('es-pro', '26w49a')))
    assert [n for _, n in board.writes] == [4096]  # 系統已經在 B 槽，只要切換
    assert board.boot_slot() == 1


def test_settings_backup_and_restore(rig, fw, tmp_path):
    board = fake.Board().load(fw('es-pro', '26w46a'))
    board.flash[0x9000:0x9004] = b'keys'
    s = rig(board)
    path = s.erase_settings()
    assert board.flash[0x9000:0x9004] == b'\xFF' * 4
    if os.name == 'posix':  # Windows 沒有這種權限位元，靠使用者資料夾的 ACL
        assert path.stat().st_mode & 0o077 == 0  # 裡面有密碼，只有本人能讀
    assert s.backups() == [path]
    s.restore_settings(path)
    assert board.flash[0x9000:0x9004] == b'keys'
    other = path.with_name('0AAAAAA-20260101-000000.nvs')
    other.write_bytes(path.read_bytes())
    with pytest.raises(device.DeviceError, match='別台'):
        s.restore_settings(other)


def test_too_big_is_blocked(rig, fw):
    f = fw('es-pro', '26w49a')
    big = image.AppImage(f.app.data + b'\0' * 1_000_000, f.app.desc, f.app.model)
    plan = rig(fake.Board().load(f)).plan(type(f)(f.model, 'x', big, f.bootloader, f.partitions))
    assert plan.blocked


def test_old_firmware_is_still_recognised(monkeypatch, fw):
    """清單只有最新版，但 OLED 壞掉的 ES-Pro 裝著舊版時，不能當成 ES-Net 直接燒下去"""
    published = catalog.load(ROOT)
    fake.install(monkeypatch, fake.Board(fake.net()).load(fw('es-pro', '26w46a')))
    monkeypatch.setattr(device.os.path, 'exists', lambda p: True)
    s = device.Session('/dev/fake')
    s.open(), s.probe(), s.read_state(published)
    assert s.state.active.title == 'ES-Pro 26w46a' and s.state.installed_model == 'es-pro'
    assert s.plan(published.fetch(published.newest('es-net', stable=True))).warned
