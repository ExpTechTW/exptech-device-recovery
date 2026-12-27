"""命令列。不帶參數就開全螢幕介面；產線或腳本用 probe／flash。"""

import argparse
import json
import sys

from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn
from rich.text import Text

from . import MODELS, VERSION, catalog, device, image, model_name, update
from .catalog import CatalogError
from .device import DeviceError
from .update import UpdateError

OK, FAILED, BLOCKED, UNSURE = 0, 1, 2, 3
MARK = {'ok': ('✓', 'green'), 'warn': ('!', 'yellow'), 'fail': ('✗', 'red')}


def _parser():
    p = argparse.ArgumentParser(prog='exptech-device-recovery', description='ExpTech 地震儀燒錄工具。不帶參數就開全螢幕介面。')
    p.add_argument('--version', action='version', version=VERSION)
    p.add_argument('--catalog', metavar='資料夾', help='用本機的 repo 取代 GitHub 上的韌體清單')
    sub = p.add_subparsers(dest='command')

    def port(q):
        q.add_argument('--port', help='序列埠；只接一台時可以不給')

    q = sub.add_parser('probe', help='只認裝置，不寫任何東西')
    port(q)
    q.add_argument('--json', action='store_true')

    q = sub.add_parser('flash', help='燒錄')
    port(q)
    q.add_argument('--fw', default='stable', metavar='版本', help='版本號、latest（最新）或 stable（最新正式版，預設）')
    q.add_argument('--file', help='燒這個本機的 firmware.bin')
    q.add_argument('--model', choices=MODELS, help='手動指定型號（偵測不出來時）')
    q.add_argument('--yes', action='store_true', help='有警告也照燒；檢查不通過的還是會擋')
    q.add_argument('--dry-run', action='store_true', help='做完檢查就停，不寫入')

    sub.add_parser('list', help='列出可以燒的版本')
    sub.add_parser('update', help='把這個工具更新到最新版')
    return p


def main(argv=None):
    args = _parser().parse_args(argv)
    update.clean()
    update.hold()
    if not args.command:
        from . import tui
        tui.run(args.catalog)
        return OK
    out = Console(highlight=False)
    try:
        return {'probe': _probe, 'flash': _flash, 'list': _list, 'update': _update}[args.command](args, out)
    except (DeviceError, CatalogError, UpdateError, image.ImageError) as e:
        out.print(f'✗ {e}', style='red', markup=False)
        if getattr(e, 'hint', ''):
            out.print(f'  {e.hint}', markup=False)
        return FAILED
    except KeyboardInterrupt:
        out.print('已中斷')
        return FAILED


def _port(args):
    if args.port:
        return args.port
    known = [p for p in device.list_ports() if p.known]
    if len(known) != 1:
        raise DeviceError('找不到裝置' if not known else '接了不只一台裝置',
                          '' if not known else '用 --port 指定：' + '、'.join(p.device for p in known))
    return known[0].device


def _connect(args, cat):
    s = device.Session(_port(args))
    try:
        s.open()
        s.probe()
        s.read_state(cat)
    except DeviceError:
        s.close(reset=True)
        raise
    return s


def _probe(args, out):
    try:
        cat = catalog.load(args.catalog)
    except CatalogError:
        cat = None
    s = _connect(args, cat)
    s.close(reset=True)
    hw, st = s.hardware, s.state
    if args.json:
        print(json.dumps({
            'port': s.port, 'id': st.id, 'mac': st.mac.hex(':'), 'model': hw.model, 'hardware': hw.hw, 'sure': hw.sure,
            'hwid_mv': hw.hwid_mv, 'oled': hw.oled, 'sensor': hw.sensor, 'flash': st.flash_size,
            'slots': [{'slot': x.letter, 'active': x.active, 'model': x.release.model if x.release else None,
                       'version': x.release.version if x.release else x.desc.version if x.desc else None}
                      for x in st.slots]}, ensure_ascii=False))
    else:
        out.print(Text(f'{model_name(hw.model)}  硬體 {hw.hw or "未知"}  ID {st.id}', 'bold'))
        for c in hw.clues:
            out.print(f'  {"·" if c.ok is None else "✓" if c.ok else "!"} {c.name}：{c.detail}', markup=False)
        for x in st.slots:
            out.print(f'  {x.letter} 槽：{x.title}{"（使用中）" if x.active else ""}', markup=False)
    return OK if hw.sure else UNSURE


def _flash(args, out):
    cat = None
    try:
        cat = catalog.load(args.catalog)
    except CatalogError:
        if not args.file:
            raise
    local = catalog.load_local(args.file) if args.file else None
    s = _connect(args, cat)
    try:
        model = args.model or s.hardware.model
        out.print(Text(f'{model_name(model)}  硬體 {s.hardware.hw or "未知"}  ID {s.state.id}  {s.port}', 'bold'))
        firmware = local
        if not firmware:
            release = (cat.newest(model) if args.fw == 'latest' else
                       cat.newest(model, stable=True) if args.fw == 'stable' else
                       next((r for r in cat.of(model) if r.version == args.fw), None))
            if not release:
                raise CatalogError(f'{model_name(model)} 沒有這個版本：{args.fw}' if model else '認不出型號，請加 --model')
            firmware = cat.fetch(release)
        plan = s.plan(firmware, args.model)
        for c in plan.checks:
            mark, color = MARK[c.level]
            out.print(Text.assemble((f'  {mark} ', color), f'{c.name}：{c.detail}'))
        if plan.blocked:
            out.print('檢查沒有通過，沒有動到裝置', style='red')
            return BLOCKED
        if args.dry_run:
            return OK
        if plan.warned and not args.yes:
            out.print('有警告，確定要燒請加 --yes；沒有動到裝置', style='yellow')
            return BLOCKED
        with Progress(TextColumn('{task.description}'), BarColumn(), TextColumn('{task.fields[word]}'), console=out) as bars:
            tasks = [bars.add_task(x.name, total=1.0, word='') for x in plan.steps]
            word = {'verify': '驗證', 'done': '完成', 'same': '相同，略過'}

            def report(i, state, fraction=0.0):
                bars.update(tasks[i], completed=fraction, word=word.get(state, f'{fraction:.0%}'))
            s.flash(plan, report)
        out.print('等待開機…')
        result = s.boot(firmware.model, firmware.release.version if firmware.release else None)
        out.print(Text(result.detail, {True: 'bold green', False: 'bold red', None: 'yellow'}[result.ok]))
        if result.ok is False and s.roll_back(plan.previous):
            s.close(reset=True)
            out.print('已切回原本的系統', style='yellow')
        return {True: OK, False: FAILED, None: UNSURE}[result.ok]
    finally:
        s.close(reset=True)


def _list(args, out):
    cat = catalog.load(args.catalog)
    for model in MODELS:
        out.print(Text(model_name(model), 'bold'))
        for r in cat.of(model):
            out.print(f'  {r.version}  {"正式版" if r.stable else "測試版"}')
    return OK


def _update(args, out):
    if not update.program():
        raise UpdateError('從原始碼執行時請用 git pull 更新')
    new = update.check()
    if not new:
        out.print(f'{VERSION} 已經是最新版')
        return OK
    with Progress(TextColumn('{task.description}'), BarColumn(), TextColumn('{task.percentage:.0f}%'), console=out) as bars:
        task = bars.add_task(f'下載 {new.version}', total=new.size)
        path = update.download(new, lambda done, total: bars.update(task, completed=done))
    update.apply(path)
    print(f'已從 {VERSION} 更新到 {new.version}')  # 執行檔已經換掉，不能再用會 import 東西的 rich
    return OK


if __name__ == '__main__':
    sys.exit(main())
