import asyncio

import pytest

import fake
from conftest import ROOT
from recovery import device, tui


@pytest.fixture
def drive(monkeypatch, tmp_path, cat):
    """開 TUI 跑一段操作。steps(pilot, app, wait)"""
    monkeypatch.setattr(device, 'backup_dir', lambda: tmp_path)
    monkeypatch.setattr(tui.catalog, 'load', lambda source: cat)

    def go(board, steps, ports=None, size=(100, 30)):
        plugged = fake.install(monkeypatch, board)
        app = tui.RecoveryApp(ROOT, list_ports=ports or plugged)

        async def main():
            async with app.run_test(size=size) as pilot:
                async def wait(screen, test=lambda: True):
                    for _ in range(400):
                        await pilot.pause(0.02)
                        if type(app.screen).__name__ == screen and app.screen.is_mounted and test():
                            await pilot.pause(0.1)
                            return
                    raise AssertionError(f'等不到 {screen}，停在 {type(app.screen).__name__}')
                await steps(pilot, app, wait)
        asyncio.run(main())
        return app
    return go


def checked(app):
    return lambda: app.screen.plan is not None


@pytest.mark.parametrize('size', [(80, 24), (100, 30), (200, 50)])
def test_plug_in_and_flash(drive, fw, size):
    board = fake.Board().load(fw('es-pro', '26w46a'))

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        await pilot.press('enter')
        await wait('VersionScreen')
        await pilot.press('home', 'enter')
        await wait('CheckScreen', checked(app))
        await pilot.press('enter')
        await wait('ResultScreen')
        assert app.screen.kind == 'pass'
    drive(board, steps, size=size)
    assert board.boot_slot() == 1 and board.resets >= 1


def test_warning_defaults_to_cancel(drive, fw):
    board = fake.Board().load(fw('es-pro', '26w49a'))

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        await pilot.press('enter')
        await wait('VersionScreen')
        await pilot.press('end', 'enter')  # 最舊的
        await wait('CheckScreen', checked(app))
        await pilot.press('enter')
        await wait('VersionScreen')
    drive(board, steps)
    assert board.writes == []


def test_doubtful_model_must_be_picked(drive, fw):
    board = fake.Board(fake.net()).load(fw('es-pro', '26w46a'))

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        assert app.screen.doubt
        await pilot.press('enter')
        await wait('Choose')
        await pilot.press('enter')  # ES-Pro
        await wait('DeviceScreen')
        assert app.model == 'es-pro' and not app.screen.doubt
    drive(board, steps)


def test_rolls_back_when_it_does_not_boot(drive, fw):
    board = fake.Board().load(fw('es-pro', '26w46a'))
    board.boots = [False, True]

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        await pilot.press('enter')
        await wait('VersionScreen')
        await pilot.press('home', 'enter')
        await wait('CheckScreen', checked(app))
        await pilot.press('enter')
        await wait('ResultScreen')
        assert app.screen.kind == 'fail' and app.screen.rolled
    drive(board, steps)
    assert board.boot_slot() == 0


def test_cannot_quit_while_writing(drive, fw):
    board = fake.Board().load(fw('es-pro', '26w46a'))

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        await pilot.press('enter')
        await wait('VersionScreen')
        await pilot.press('home', 'enter')
        await wait('CheckScreen', checked(app))
        board.delay = 0.04
        await pilot.press('enter')
        await wait('FlashScreen')
        await pilot.press('q', 'ctrl+c', 'ctrl+q', 'escape')
        await pilot.pause(0.2)
        assert app.is_running and app.busy
        board.delay = 0
        await wait('ResultScreen')
        await pilot.press('q')
    drive(board, steps)
    assert board.boot_slot() == 1


def test_erase_needs_the_id(drive, fw):
    board = fake.Board().load(fw('es-pro', '26w46a'))

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        await pilot.press('end', 'up', 'enter')
        await wait('Ask')
        await pilot.press(*'yes', 'enter')
        assert type(app.screen).__name__ == 'Ask' and board.flash[0x1000] == 0xE9
        for _ in range(3):
            await pilot.press('backspace')
        await pilot.press(*'1f62ff0', 'enter')
        await wait('DeviceScreen', lambda: not app.busy and board.flash[0x1000] == 0xFF)
        await pilot.pause(0.2)
        assert app.session.state.slots == []
    drive(board, steps)


def test_unplug_goes_back_and_next_board_starts(drive, fw):
    board, plugged = fake.Board().load(fw('es-pro', '26w46a')), [True]
    port = device.Port('/dev/cu.usbserial-10', 'CH340', True)

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        plugged[0] = False
        await wait('ConnectScreen')
        plugged[0] = True
        await wait('DeviceScreen')
    drive(board, steps, ports=lambda: [port] if plugged[0] else [])


def test_two_ports_ask(drive, fw):
    ports = [device.Port(f'/dev/cu.usbserial-{i}', 'CH340', True) for i in (10, 20)]

    async def steps(pilot, app, wait):
        await pilot.pause(0.5)
        assert app.session is None
        await pilot.press('down', 'enter')
        await wait('DeviceScreen')
        assert app.session.port == '/dev/cu.usbserial-20'
    drive(fake.Board().load(fw('es-pro', '26w46a')), steps, ports=lambda: ports)


def test_wrong_local_file(drive, fw, tmp_path):
    bad = tmp_path / 'firmware.bin'
    bad.write_bytes(fw('es-net', '26w49a').app.data)
    board = fake.Board().load(fw('es-pro', '26w46a'))

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        await pilot.press('down', 'enter')
        await wait('Ask')
        app.screen.query_one('Input').value = str(bad)
        await pilot.press('enter')
        await wait('CheckScreen', checked(app))
        assert app.screen.plan.blocked
        await pilot.press('right', 'enter')
        await pilot.pause(0.3)
    drive(board, steps)
    assert board.writes == []


def test_switch_slot_rolls_back_too(drive, fw):
    board = fake.Board().load(fw('es-pro', '26w46a')).load(fw('es-pro', '26w41a'), 1)
    board.boots = [False, True]

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        await pilot.press('down', 'down', 'enter')
        await wait('Confirm')
        await pilot.press('right', 'enter')
        await wait('ResultScreen')
        assert app.screen.kind == 'fail' and app.screen.rolled
    drive(board, steps)
    assert board.boot_slot() == 0
