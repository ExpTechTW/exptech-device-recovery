"""自我更新。不連網路，用假的 GitHub 回應與假的執行檔"""

import asyncio
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time

import pytest

import fake
from conftest import ROOT
from recovery import cli, tui, update
from recovery.catalog import CatalogError
from test_tui import drive  # noqa: F401

NEW = b'new program'
SHA = hashlib.sha256(NEW).hexdigest()


@pytest.fixture
def exe(monkeypatch, tmp_path, tmp_path_factory):
    """假裝成打包好的執行檔"""
    path = tmp_path / ('tool [1].exe' if os.name == 'nt' else 'tool [1]')
    path.write_bytes(b'old program')
    path.chmod(0o755)
    lock = tmp_path_factory.mktemp('cache') / 'running.lock'
    monkeypatch.setattr(update, 'program', lambda: path)
    monkeypatch.setattr(update, 'lock_path', lambda: lock)
    monkeypatch.setattr(update, '_lock', None)
    return path


@pytest.fixture
def github(monkeypatch):
    """github(版本) → 之後 http_get 都回這個版本的 release"""
    def set_(version='9.0.0', sha256=SHA, data=NEW, names=tuple(update.ASSETS.values())):
        latest = {'version': version, 'files': {n: {'size': len(data), 'sha256': sha256} for n in names}}

        def get(url, progress=lambda done, total: None, **_):
            if url == update.LATEST:
                return json.dumps(latest).encode()
            progress(len(data), len(data))
            return data
        monkeypatch.setattr(update, 'http_get', get)
    set_()
    return set_


@pytest.fixture
def runs(monkeypatch):
    """新版試跑時印出的版本"""
    def set_(said='9.0.0', code=0):
        monkeypatch.setattr(update.subprocess, 'run',
                            lambda a, **_: subprocess.CompletedProcess(a, code, f'{said}\r\n'.encode(), b''))
    set_()
    return set_


def files(exe):
    return sorted(p.name for p in exe.parent.iterdir())


@pytest.mark.parametrize('current, latest, newer', [
    ('2.0.0', '2.0.1', True), ('2.0.0', '2.0.0', False), ('2.0.0', '1.3.0', False), ('2.9.0', '2.10.0', True),
    ('2.0.0', 'v2.1.0', True), ('2.0.0', 'nightly', False)])
def test_only_newer_versions(monkeypatch, github, current, latest, newer):
    monkeypatch.setattr(update, 'VERSION', current)
    github(latest)
    assert bool(update.check()) is newer


def test_picks_the_file_for_this_platform(github):
    assert update.check().url == f'{update.SITE}/download/9.0.0/{update.ASSETS[sys.platform]}'


def test_release_without_this_platform(github):
    github(names=())
    with pytest.raises(update.UpdateError, match='平台'):
        update.check()


@pytest.mark.parametrize('answer', [b'', b'<html>', b'[]', b'{}', b'{"version": "9.0.0"}', b'{"version": 9, "files": {}}',
                                    json.dumps({'version': '9.0.0', 'files': dict.fromkeys(
                                        update.ASSETS.values(), {'size': 1})}).encode()])
def test_strange_answer(monkeypatch, answer):
    monkeypatch.setattr(update, 'http_get', lambda *a, **k: answer)
    with pytest.raises(update.UpdateError):
        update.check()


def test_replaces_itself(exe, github, runs):
    path = update.download(update.check())
    assert exe.read_bytes() == b'old program'  # 還沒 apply() 就不能動
    assert path.parent == exe.parent and path.suffix == exe.suffix
    update.apply(path)
    assert exe.read_bytes() == NEW
    if os.name == 'posix':
        assert stat.S_IMODE(exe.stat().st_mode) == 0o755
        assert files(exe) == [exe.name]
    else:
        assert len(files(exe)) == 2  # 舊的先改名，下次啟動才刪
        (exe.parent / f'{exe.name}.keep.old').write_bytes(b'')
        update.clean()
        assert files(exe) == [exe.name, f'{exe.name}.keep.old']


def test_corrupt_download_is_refused(exe, github, runs):
    github(sha256='0' * 64)
    with pytest.raises(update.UpdateError, match='損毀'):
        update.download(update.check())
    assert exe.read_bytes() == b'old program' and files(exe) == [exe.name]


@pytest.mark.parametrize('result', [('9.0.0', 1), ('8.0.0', 0), ('', 0)])
def test_new_version_must_run_first(exe, github, runs, result):
    runs(*result)
    with pytest.raises(update.UpdateError, match='跑不起來'):
        update.download(update.check())
    assert exe.read_bytes() == b'old program' and files(exe) == [exe.name]


def test_file_that_is_not_a_program(exe, github):
    with pytest.raises(update.UpdateError, match='跑不起來'):  # 真的去執行
        update.download(update.check())
    assert files(exe) == [exe.name]


@pytest.mark.skipif(os.name == 'nt' or not hasattr(os, 'geteuid') or os.geteuid() == 0, reason='要有 POSIX 權限')
def test_folder_without_permission(exe, github, runs):
    exe.parent.chmod(0o555)
    try:
        with pytest.raises(update.UpdateError, match='沒有權限'):
            update.download(update.check())
    finally:
        exe.parent.chmod(0o755)


@pytest.mark.skipif(os.name != 'nt', reason='只有 Windows 會鎖住執行中的 exe')
def test_replaces_a_running_exe(exe):
    shutil.copy(os.path.join(os.environ['SystemRoot'], 'System32', 'PING.EXE'), exe)
    running = subprocess.Popen([str(exe), '-n', '30', '127.0.0.1'], stdout=subprocess.DEVNULL)
    try:
        with pytest.raises(OSError):
            exe.write_bytes(b'')  # 確定真的鎖住了
        path = exe.with_name('new.exe')
        path.write_bytes(NEW)
        update.apply(path)
        assert exe.read_bytes() == NEW and running.poll() is None
        update.clean()  # 還在跑，刪不掉也不能出錯
        assert len(files(exe)) == 2
    finally:
        running.kill()
        running.wait()


def test_child_does_not_inherit_pyinstaller_paths(monkeypatch):
    monkeypatch.setenv('LD_LIBRARY_PATH', '/tmp/_MEI1')
    monkeypatch.setenv('LD_LIBRARY_PATH_ORIG', '/opt/lib')
    env = update._env()
    assert env['LD_LIBRARY_PATH'] == '/opt/lib' and env['PYINSTALLER_RESET_ENVIRONMENT'] == '1'
    monkeypatch.delenv('LD_LIBRARY_PATH_ORIG')
    assert 'LD_LIBRARY_PATH' not in update._env()


def test_command(exe, github, runs, capsys):
    assert cli.main(['update']) == cli.OK
    assert '9.0.0' in capsys.readouterr().out and exe.read_bytes() == NEW
    github('1.3.0')
    assert cli.main(['update']) == cli.OK
    assert '已經是最新版' in capsys.readouterr().out


def test_command_from_source(capsys):
    assert cli.main(['update']) == cli.FAILED
    assert 'git pull' in capsys.readouterr().out


@pytest.fixture
def other_window(exe):
    """開另一個行程，像使用者開了第二個視窗"""
    code = ('import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from recovery import update; '
            'update.program = update.lock_path = lambda: Path(sys.argv[2]); update.hold(); print(1, flush=True); '
            'sys.stdin.read()')
    p = subprocess.Popen([sys.executable, '-c', code, str(ROOT), str(update.lock_path())],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert p.stdout.readline().strip() == b'1'

    def close():
        p.stdin.close()
        p.wait(10)
    yield close
    if p.poll() is None:
        p.kill()
        p.wait()


def test_waits_for_other_windows(exe, github, runs, other_window):
    update.hold()
    assert not update.alone()
    with pytest.raises(update.UpdateError, match='別的視窗'):
        update.download(update.check())
    path = exe.with_name('new')
    path.write_bytes(NEW)
    with pytest.raises(update.UpdateError, match='別的視窗'):
        update.apply(path)
    assert exe.read_bytes() == b'old program' and files(exe) == [exe.name]
    other_window()
    assert update.alone()


def test_tui_updates_before_connecting(drive, fw, exe, github, runs):  # noqa: F811
    async def steps(pilot, app, wait):
        for _ in range(200):
            await pilot.pause(0.02)
            assert app.session is None
            if app.return_value:
                return
        raise AssertionError('沒有結束')
    board = fake.Board().load(fw('es-pro', '26w46a'))
    app = drive(board, steps)
    assert app.return_value.read_bytes() == NEW and exe.read_bytes() == b'old program' and board.resets == 0


def test_tui_failure_keeps_going(drive, fw, exe, github, runs):  # noqa: F811
    runs(code=1)

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        assert ['跑不起來' in n.message for n in app._notifications] == [True]
        app.restart()
        await wait('DeviceScreen')  # 同一次執行不會再試
        assert len(app._notifications) == 1
    assert drive(fake.Board().load(fw('es-pro', '26w46a')), steps).return_value is None
    assert exe.read_bytes() == b'old program' and not [n for n in files(exe) if n.startswith('.exptech-update-')]


def test_tui_can_skip(drive, fw, exe, github, runs, monkeypatch):  # noqa: F811
    real = update.http_get

    def slow(url, progress=lambda done, total: None, **k):
        for _ in range(500 if url != update.LATEST else 0):
            time.sleep(0.02)
            progress(1, len(NEW))
        return real(url, progress, **k)
    monkeypatch.setattr(update, 'http_get', slow)

    async def steps(pilot, app, wait):
        await wait('Updating')
        await pilot.press('escape')
        await wait('DeviceScreen')
    assert drive(fake.Board().load(fw('es-pro', '26w46a')), steps).return_value is None
    assert exe.read_bytes() == b'old program'


def test_tui_late_answer_waits_for_the_flash(drive, fw, exe, github, runs, monkeypatch):  # noqa: F811
    board, newer = fake.Board().load(fw('es-pro', '26w46a')), update.check()
    monkeypatch.setattr(update, 'check', lambda **_: None)  # 開啟時還沒有結果

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        app.checked(newer)
        await pilot.press('enter')
        await wait('VersionScreen')
        await pilot.press('home', 'enter')
        await wait('CheckScreen', lambda: app.screen.plan)
        await pilot.press('enter')
        await wait('ResultScreen')
        assert app.screen.kind == 'pass' and not app.updating
        await pilot.press('enter')
        for _ in range(200):
            await pilot.pause(0.02)
            if app.return_value:
                return
        raise AssertionError('燒完沒有更新')
    drive(board, steps)


def test_tui_waits_while_another_window_is_open(drive, fw, exe, github, runs, other_window):  # noqa: F811
    update.hold()

    async def steps(pilot, app, wait):
        await wait('DeviceScreen')
        assert app.newer and not app._notifications
    assert drive(fake.Board().load(fw('es-pro', '26w46a')), steps).return_value is None


def test_run_reopens_the_old_version_when_it_cannot_replace(monkeypatch, exe):
    seen = []

    class App:
        session = None

        def __init__(self, source, update_error=''):
            seen.append(update_error)

        def run(self):
            return None if seen[-1] else exe.with_name('gone')
    monkeypatch.setattr(tui, 'RecoveryApp', App)
    tui.run()
    assert len(seen) == 2 and '換不掉' in seen[1] and exe.read_bytes() == b'old program'


def test_tui_offline_says_nothing(monkeypatch, exe):
    def down(*a, **k):
        raise CatalogError('連不上伺服器')
    monkeypatch.setattr(update, 'http_get', down)

    async def main():
        app = tui.RecoveryApp(ROOT, list_ports=lambda: [])
        async with app.run_test() as pilot:
            await pilot.pause(0.3)
            assert not app.checking and app.newer is None and not app._notifications
            assert type(app.screen).__name__ == 'ConnectScreen'
    asyncio.run(main())
