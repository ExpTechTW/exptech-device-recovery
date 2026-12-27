"""全螢幕介面。每個步驟一個 Screen；碰序列埠的事都在背景執行緒跑。"""

import sys
import time
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.theme import Theme
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from . import MODELS, VERSION, catalog, device, image, model_name, update
from .catalog import CatalogError
from .device import DeviceError
from .update import UpdateError

GREEN, AMBER, RED, BLUE, TEXT, DIM, LINE = \
    '#3ddc84', '#ffb84d', '#ff6b6b', '#6cb6ff', '#e6edf3', '#8494a5', '#2b3745'

THEME = Theme(name='recovery', primary=GREEN, secondary=BLUE, accent=GREEN, success=GREEN, warning=AMBER,
              error=RED, foreground=TEXT, background='#0b0f14', surface='#10161d', panel='#18212b')

STEPS = ('連接', '識別', '選版本', '檢查', '燒錄', '完成')
SPIN = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
LEVEL = {'ok': ('✓', GREEN), 'warn': ('!', AMBER), 'fail': ('✗', RED), 'info': ('·', DIM)}

BOARD = r'''
      ╭──────────────────╮
  ╶──┤▐  E X P T E C H   │
      ╰──────────────────╯'''


def lines(*rows):
    """rows：每列是一串 (文字, 樣式)"""
    out = Text()
    for i, row in enumerate(rows):
        if i:
            out.append('\n')
        for text, style in row:
            out.append(text, style)
    return out


def pad(text, width):
    """補空白到指定的顯示寬度（中文字佔兩格）"""
    return text + ' ' * max(0, width - Text(text).cell_len)


def bar(fraction, width, color=GREEN):
    done = round(max(0.0, min(1.0, fraction)) * width)
    out = Text('━' * done, color)
    out.append('━' * (width - done), LINE)
    return out


# ---------------------------------------------------------------- 共用的畫面外框


class Base(Screen):
    STEP = 0
    HINT = 'Q 離開'
    BINDINGS = [Binding('q', 'app.leave', show=False), Binding('escape', 'back', show=False)]

    def compose(self):
        with Horizontal(id='top'):
            yield Static(Text.assemble(('▌', GREEN), ('EXPTECH', f'bold {TEXT}'), (' RECOVERY', f'bold {GREEN}'),
                                       (f'  {VERSION}', DIM)), id='brand')
            yield Static('', id='who')
        yield Static(self._stepper(), id='stepper')
        with Container(id='body'):
            with Vertical(id='column'):
                yield from self.body()
        yield Static(Text(self.HINT, DIM), id='hint')

    def _stepper(self):
        out = Text(justify='center')
        for i, name in enumerate(STEPS):
            if i:
                out.append(' ─ ' if i > self.STEP else ' ━ ', LINE if i > self.STEP else GREEN)
            if i < self.STEP:
                out.append(f'✓ {name}', GREEN)
            elif i == self.STEP:
                out.append(f' {name} ', f'bold #0b0f14 on {self.step_color()}')
            else:
                out.append(name, DIM)
        return out

    def on_mount(self):
        s = self.app.session
        if s and s.state:
            self.query_one('#who', Static).update(Text(f'{s.state.id}  ·  {Path(s.port).name}', DIM))
        self.ready()

    def ready(self):
        pass

    def step_color(self):
        return GREEN

    def action_back(self):
        pass

    def ui(self, fn, *args, **kwargs):
        """從背景執行緒回到介面執行緒；畫面已經關掉就不做"""
        if self.is_attached:
            self.app.call_from_thread(fn, *args, **kwargs)


class Menu(OptionList):
    """↑↓ 選、Enter 確定的清單"""


def option(title, note='', ident=None, disabled=False, color=TEXT):
    row = Text(title, DIM if disabled else color)
    if note:
        row.append(f'\n{note}', DIM)
    return Option(row, id=ident, disabled=disabled)


# ---------------------------------------------------------------- 對話框


class Dialog(ModalScreen):
    BINDINGS = [Binding('escape', 'cancel', show=False), Binding('left', 'app.focus_previous', show=False),
                Binding('right', 'app.focus_next', show=False)]

    def __init__(self, title, text, color=AMBER):
        super().__init__()
        self.heading, self.text, self.color = title, text, color

    def compose(self):
        with Vertical(id='dialog') as box:
            box.styles.border = ('round', self.color)
            yield Static(Text(self.heading, f'bold {self.color}'))
            yield Static(Text(self.text, TEXT), id='dialog-text')
            yield from self.controls()

    def action_cancel(self):
        self.dismiss(None)


class Confirm(Dialog):
    def __init__(self, title, text, yes='確定', color=AMBER):
        super().__init__(title, text, color)
        self.yes = yes

    def controls(self):
        with Horizontal(id='buttons'):
            yield Button('取消', id='no')
            yield Button(self.yes, id='yes', variant='warning' if self.color == AMBER else 'error')

    def on_mount(self):
        self.query_one('#no').focus()

    @on(Button.Pressed)
    def pressed(self, event):
        self.dismiss(event.button.id == 'yes')


class Ask(Dialog):
    """要使用者打一段文字。expect：一定要打對才能確定"""

    def __init__(self, title, text, expect='', placeholder='', color=AMBER):
        super().__init__(title, text, color)
        self.expect, self.placeholder = expect, placeholder

    def controls(self):
        yield Input(placeholder=self.placeholder or f'輸入 {self.expect}')
        yield Static(Text('Enter 確定   Esc 取消', DIM), id='dialog-hint')

    @on(Input.Submitted)
    def submitted(self, event):
        value = event.value.strip()
        if self.expect and value.upper() != self.expect.upper():
            self.query_one('#dialog-hint', Static).update(Text(f'不符，請輸入 {self.expect}，或按 Esc 取消', RED))
        elif value:
            self.dismiss(value)


class Choose(Dialog):
    def __init__(self, title, text, options, color=AMBER):
        super().__init__(title, text, color)
        self.options = options

    def controls(self):
        yield Menu(*self.options)

    @on(OptionList.OptionSelected)
    def selected(self, event):
        self.dismiss(event.option.id)


class Updating(Dialog):
    """下載新版工具。成功就結束介面，由 run() 換掉執行檔再重開；失敗就關掉，回傳原因"""

    def __init__(self, new):
        super().__init__(f'工具有新版，正在更新到 {new.version}', '下載中', GREEN)
        self.new = new

    def controls(self):
        yield Static(Text('完成後會自動重開   Esc 這次先不更新', DIM), id='dialog-hint')

    def on_mount(self):
        self.fetch()

    def say(self, text):
        self.query_one('#dialog-text', Static).update(text)

    @work(thread=True)
    def fetch(self):
        worker, last = get_current_worker(), [0.0]

        def ui(fn, *args):
            if not worker.is_cancelled:
                self.app.call_from_thread(fn, *args)

        def progress(done, total):
            if worker.is_cancelled:
                raise UpdateError('已取消')
            if done >= self.new.size:
                ui(self.say, Text('檢查新版能不能執行', TEXT))
            elif time.monotonic() - last[0] > 0.1:
                last[0] = time.monotonic()
                ui(self.say, Text.assemble(bar(done / self.new.size, 40), (f'  {done / self.new.size:4.0%}', GREEN)))
        try:
            path = update.download(self.new, progress)
        except UpdateError as e:
            ui(self.dismiss, str(e))
        else:
            if worker.is_cancelled:
                update.discard(path)
            else:
                ui(self.app.exit, path)


# ---------------------------------------------------------------- 1 連接


class ConnectScreen(Base):
    STEP = 0
    HINT = '↑↓ 選擇   Enter 連接   Q 離開'
    BINDINGS = [Binding('enter', 'retry', show=False)]

    def __init__(self, skip=(), note=''):
        super().__init__()
        self.skip, self.note = set(skip), note  # skip：還插著、不要自動連的埠
        self.ports, self.connecting, self.error = None, False, None
        self.tick, self.stage = 0, ''

    def body(self):
        yield Static(Text(BOARD, GREEN), id='board')
        yield Static('', id='status')
        yield Menu(id='ports')

    def ready(self):
        self.query_one('#ports').display = False
        self.set_interval(0.12, self.animate)
        self.set_interval(0.8, self.poll)
        self.poll()

    @work(thread=True, exclusive=True, group='poll')
    def poll(self):
        if not self.connecting:
            found = self.app.list_ports()
            self.ui(self.show, found)

    def show(self, ports):
        if self.connecting or self.app.checking or self.app.updating or self.app.start_update():
            return
        here = {p.device for p in ports}
        if not self.skip <= here:
            self.skip &= here  # 拔掉過的，再插上就重新連
            self.error, self.note = None, ''
        if ports != self.ports:
            self.ports = ports
            menu = self.query_one('#ports', Menu)
            menu.clear_options()
            menu.add_options([option(f'{Path(p.device).name}', p.name, p.device) for p in ports])
            menu.display = len(ports) > 1 or bool(ports and not ports[0].known)
            if menu.display:
                menu.highlighted = 0
                menu.focus()
        known = [p for p in ports if p.known]
        if len(known) == 1 and known[0].device not in self.skip:
            self.connect(known[0].device)

    def animate(self):
        self.tick += 1
        spin = SPIN[self.tick % len(SPIN)]
        if self.connecting or self.app.checking:
            rows = [[(f'{spin} ', GREEN), (self.stage if self.connecting else '檢查工具有沒有新版', f'bold {TEXT}')]]
        elif self.error:
            rows = [[('✗ ', RED), (str(self.error), f'bold {RED}')]]
            if getattr(self.error, 'hint', ''):
                rows.append([(self.error.hint, TEXT)])
            rows.append([('Enter 重試，或拔掉再接一次', DIM)])
        elif self.ports and self.skip:
            rows = [[(self.note or '裝置還接著', f'bold {TEXT}')], [('換下一台，或按 Enter 重新連接這一台', DIM)]]
        elif self.ports and len(self.ports) > 1:
            rows = [[('有不只一個裝置，請選要燒的那一台', f'bold {TEXT}')]]
        elif self.ports:
            rows = [[('這個裝置不確定是不是地震儀，按 Enter 連接', f'bold {TEXT}')]]
        else:
            rows = [[(f'{spin} ', GREEN), ('等待裝置', f'bold {TEXT}')],
                    [('用 USB 線把地震儀接上電腦，會自動開始', DIM)],
                    [('接了沒反應：換一條能傳資料的線，Windows 請裝 CH340 驅動程式', DIM)]]
        text = lines(*rows)
        text.justify = 'center'
        self.query_one('#status', Static).update(text)

    def action_retry(self):
        if not self.connecting and not self.app.updating and self.ports:
            menu = self.query_one('#ports', Menu)
            pick = self.ports[menu.highlighted or 0] if menu.display else self.ports[0]
            self.connect(pick.device)

    @on(OptionList.OptionSelected)
    def picked(self, event):
        if not self.connecting:
            self.connect(event.option.id)

    def connect(self, port):
        self.connecting, self.error, self.stage = True, None, '連接裝置'
        self.skip.add(port)
        self.query_one('#ports').display = False
        self._connect(port)

    @work(thread=True, exclusive=True, group='connect')
    def _connect(self, port):
        session = self.app.session_factory(port)
        try:
            session.open()
            self.stage = '偵測型號'
            session.probe()
            self.stage = '下載韌體清單'
            self.app.load_catalog()
            self.stage = '讀取目前的系統'
            session.read_state(self.app.catalog)
        except DeviceError as e:
            session.close(reset=True)
            self.ui(self.failed, e)
        except Exception as e:  # 沒料到的錯誤也要讓使用者看得到，不要整個程式掛掉
            session.close(reset=True)
            self.ui(self.failed, DeviceError(f'{type(e).__name__}：{e}'))
        else:
            self.ui(self.app.connected, session)

    def failed(self, error):
        self.connecting, self.error, self.ports = False, error, None


# ---------------------------------------------------------------- 2 識別


class DeviceScreen(Base):
    STEP = 1
    HINT = '↑↓ 選擇   Enter 確定   Esc 換一台   Q 離開'

    def body(self):
        with Horizontal(id='split'):
            with VerticalScroll(id='card', can_focus=False):
                yield Static(self.card(), id='card-text')
            yield Menu(id='actions')

    def ready(self):
        self.fill()
        self.query_one('#actions').focus()
        self.set_interval(1, self.watch_cable)
        if self.app.catalog_error:
            self.notify(self.app.catalog_error, title='拿不到韌體清單', severity='warning', timeout=10)
        elif self.app.catalog and self.app.catalog.offline:
            self.notify('用上次下載的清單', title='沒有網路', severity='warning')

    @work(thread=True, exclusive=True, group='cable')
    def watch_cable(self):
        port = self.app.session.port if self.app.session else None
        if port and not self.app.busy and all(p.device != port for p in self.app.list_ports()):
            self.ui(self.app.restart)

    @property
    def doubt(self):
        """型號不能直接相信的原因；沒有就是空字串"""
        s = self.app.session
        if self.app.manual_model:
            return ''
        hw, installed = s.hardware, s.state.installed_model
        if hw.model is None:
            return '認不出型號，請指定'
        if installed and installed != hw.model:
            return f'硬體像 {model_name(hw.model)}，但裡面裝的是 {model_name(installed)}'
        return '' if hw.sure else '判斷依據不齊，請確認型號'

    def card(self):
        s = self.app.session
        st, hw = s.state, s.hardware
        name = model_name(self.app.model) if self.app.model else '認不出型號'
        rows = [[(name, f'bold {GREEN if not self.doubt else AMBER}'),
                 (f'   硬體 {hw.hw}' if hw.hw else '', TEXT), ('   手動指定' if self.app.manual_model else '', AMBER)],
                [(f'ID {st.id}', TEXT)]]
        if self.doubt:
            rows += [[('! ', AMBER), (self.doubt, AMBER)]]
        rows += [[], [('判斷依據', DIM)]]
        for c in hw.clues:
            mark, color = LEVEL['ok' if c.ok else 'info' if c.ok is None else 'warn']
            rows.append([(f' {mark} ', color), (pad(c.name, 10), TEXT), (c.detail, DIM)])
        rows += [[], [('系統', DIM)]]
        if not st.slots:
            rows.append([(' · ', DIM), ('空白，或分割表損毀', AMBER)])
        for slot in st.slots:
            rows.append([(f' {slot.letter}  ', GREEN if slot.active else DIM),
                         (slot.title, TEXT if slot.desc else DIM), ('  ◀ 使用中' if slot.active else '', GREEN)])
            if slot.desc and not slot.release:
                rows.append([(f'    {slot.desc.version}', DIM)])
        rows += [[], [('晶片', DIM)], [(f' {st.chip}', TEXT)],
                 [(f' Flash {st.flash_size >> 20} MB   MAC {":".join(f"{b:02X}" for b in st.mac)}', DIM)]]
        return lines(*rows)

    def fill(self):
        self.query_one('#card-text', Static).update(self.card())
        st, cat = self.app.session.state, self.app.catalog
        newest = cat.newest(self.app.model) if cat and self.app.model else None
        other = next((s for s in st.slots if not s.active and s.desc), None)
        menu = self.query_one('#actions', Menu)
        keep = menu.highlighted
        menu.clear_options()
        options = []
        if self.doubt:
            options.append(option('指定型號', self.doubt, 'model', color=AMBER))
        options.append(option('燒錄韌體', f'最新是 {newest.version}' if newest else
                              '要先指定型號' if cat else '沒有網路，拿不到清單', 'flash', disabled=not newest, color=GREEN))
        options.append(option('燒錄本機檔案', '自己編譯的 firmware.bin', 'local', disabled=not self.app.model))
        if other and st.active:
            options.append(option(f'切換到 {other.letter} 槽', f'{other.title}，不用重新燒錄', 'switch'))
        has_settings = any((p.type, p.subtype) == (1, 2) for p in st.parts)
        if has_settings:
            options.append(option('備份設定', 'Wi-Fi、金鑰、校正值', 'backup'))
            if self.app.session.backups():
                options.append(option('還原設定', '用這台裝置之前的備份', 'restore'))
            options.append(option('清除設定', '回到剛出廠的狀態，系統不動', 'wipe', color=AMBER))
        options.append(option('整顆清除', '系統與設定全部刪掉', 'erase', color=RED))
        if not self.doubt:
            options.append(option('型號不對？', '手動指定', 'model'))
        menu.add_options(options)
        menu.highlighted = min(keep, len(options) - 1) if keep is not None else 0

    def action_back(self):
        if not self.app.busy:
            self.app.restart(skip=True)

    @on(OptionList.OptionSelected)
    def chosen(self, event):
        if not self.app.busy:
            getattr(self, f'do_{event.option.id}')()

    def guarded(self, action):
        """型號有疑慮就先請使用者指定，指定完再做"""
        if self.doubt:
            self.do_model(then=action)
        else:
            action()

    def do_model(self, then=None):
        def done(model):
            if model:
                self.app.manual_model = model if model != self.app.session.hardware.model else None
                if self.app.manual_model is None and self.doubt:
                    self.app.manual_model = model
                self.fill()
                if then:
                    then()
        self.app.push_screen(Choose('這台是哪個型號？', '看外殼：有螢幕的是 ES-Pro，沒有螢幕的是 ES-Net。\n選錯會讓裝置無法正常運作。',
                                    [option(name, ident=m) for m, name in MODELS.items()]), done)

    def do_flash(self):
        self.guarded(lambda: self.app.push_screen(VersionScreen()))

    def do_local(self):
        def done(path):
            if path:
                self.app.push_screen(CheckScreen(path=path.strip('\'"')))
        self.guarded(lambda: self.app.push_screen(
            Ask('燒錄本機檔案', '輸入或拖曳 firmware.bin 到這裡', placeholder='檔案路徑', color=BLUE), done))

    def do_switch(self):
        slot = next(s for s in self.app.session.state.slots if not s.active and s.desc)

        def done(yes):
            if yes:
                self.app.push_screen(FlashScreen(switch=slot))
        self.app.push_screen(Confirm(f'切換到 {slot.letter} 槽', f'下次開機改用 {slot.title}。', '切換'), done)

    def do_backup(self):
        self.job('備份設定', lambda s: f'存到 {s.backup_settings()}\n裡面有 Wi-Fi 密碼，不要傳給別人')

    def do_restore(self):
        files = self.app.session.backups()

        def done(path):
            if path:
                self.job('還原設定', lambda s: s.restore_settings(path) or '完成')
        self.app.push_screen(Choose('還原設定', '目前的設定會被蓋掉。', [option(f.stem, ident=str(f)) for f in files[:8]]),
                             done)

    def do_wipe(self):
        self.danger('清除設定', 'Wi-Fi、金鑰、校正值會被刪掉，要重新設定才能用。\n會先自動備份。',
                    lambda s: f'完成。備份在 {s.erase_settings()}')

    def do_erase(self):
        def erase(s):
            saved = s.erase_all()
            return f'完成，要重新燒錄才能用。{f"設定備份在 {saved}" if saved else ""}'
        self.danger('整顆清除', '系統與設定全部刪掉，裝置會變成空白板。\n設定會先自動備份。', erase, RED)

    def danger(self, title, text, action, color=AMBER):
        ident = self.app.session.state.id

        def done(value):
            if value:
                self.job(title, action)
        self.app.push_screen(Ask(title, f'{text}\n\n確定的話，輸入裝置 ID：{ident}', expect=ident, color=color), done)

    @work(thread=True, exclusive=True, group='job')
    def job(self, title, action):
        """短的工作：做完跳通知，重新讀狀態"""
        self.app.busy = True
        self.ui(self.notify, '請不要拔線', title=title)
        try:
            message = action(self.app.session)
            self.app.session.read_state(self.app.catalog)
            self.ui(self.notify, message, title=title, timeout=12)
        except (DeviceError, OSError) as e:
            self.ui(self.notify, f'{e}\n{getattr(e, "hint", "")}', title=f'{title}失敗', severity='error', timeout=15)
        finally:
            self.app.busy = False
        self.ui(self.fill)


# ---------------------------------------------------------------- 3 選版本


class VersionScreen(Base):
    STEP = 2
    HINT = '↑↓ 選擇   Enter 確定   Esc 返回'

    def body(self):
        yield Static(Text(f'{model_name(self.app.model)} 的版本', f'bold {TEXT}'), classes='heading')
        yield Menu(id='versions')

    def ready(self):
        releases = self.app.catalog.of(self.app.model)
        active = self.app.session.state.active
        current = active.release if active else None
        newest, stable = releases[0], self.app.catalog.newest(self.app.model, stable=True)
        # 預設停在正式版；但裝置已經比它新時，停在最新的，免得一路 Enter 變成降版
        start = stable if stable and (not current or stable.key > current.key) else newest
        rows = []
        for r in releases:
            row = Text(pad(r.version, 10), f'bold {TEXT}')
            row.append(pad('正式版' if r.stable else '測試版', 8), GREEN if r.stable else DIM)
            tags = [t for t, on_ in (('最新', r is newest), ('目前使用中', current and r.version == current.version
                                                          and r.model == current.model)) if on_]
            row.append('  '.join(tags), BLUE)
            if current and r.key < current.key:
                row.append('較舊', DIM)
            rows.append(Option(row, id=r.version))
        menu = self.query_one('#versions', Menu)
        menu.add_options(rows)
        menu.highlighted = releases.index(start)
        menu.focus()

    @on(OptionList.OptionSelected)
    def chosen(self, event):
        release = next(r for r in self.app.catalog.of(self.app.model) if r.version == event.option.id)
        self.app.push_screen(CheckScreen(release=release))

    def action_back(self):
        self.app.pop_screen()


# ---------------------------------------------------------------- 4 檢查


class CheckScreen(Base):
    STEP = 3
    HINT = '←→ 選擇   Enter 確定   Esc 返回'
    BINDINGS = [Binding('left', 'app.focus_previous', show=False), Binding('right', 'app.focus_next', show=False)]

    def __init__(self, release=None, path=None):
        super().__init__()
        self.release, self.path, self.plan = release, path, None

    def body(self):
        yield Static(Text('燒錄前檢查', f'bold {TEXT}'), classes='heading')
        yield Static('', id='checks')
        with Horizontal(id='buttons'):
            yield Button('返回', id='no')
            yield Button('開始燒錄', id='go', variant='success', disabled=True)

    def ready(self):
        self.show_wait('準備韌體')
        self.prepare()

    def show_wait(self, text, fraction=None):
        row = Text(f'  {text}  ', DIM)
        if fraction is not None:
            row.append_text(bar(fraction, 30))
        self.query_one('#checks', Static).update(row)

    @work(thread=True, exclusive=True)
    def prepare(self):
        what = {'bootloader': '開機程式', 'partitions': '分割表', 'firmware': '系統'}
        last = [0.0]

        def progress(done, total, name):
            if time.monotonic() - last[0] > 0.1:
                last[0] = time.monotonic()
                self.ui(self.show_wait, f'下載{what.get(name, name)}', done / total if total else None)
        try:
            firmware = self.app.catalog.fetch(self.release, progress) if self.release else catalog.load_local(self.path)
            plan = self.app.session.plan(firmware, self.app.manual_model)
        except (CatalogError, image.ImageError, DeviceError) as e:
            self.ui(self.failed, str(e))
        else:
            self.ui(self.show, plan)

    def failed(self, message):
        self.query_one('#checks', Static).update(lines([('✗ ', RED), (message, f'bold {RED}')],
                                                       [('沒有動到裝置。', DIM)]))
        self.query_one('#no').focus()

    def show(self, plan):
        self.plan = plan
        rows = []
        for c in plan.checks:
            mark, color = LEVEL[c.level]
            rows.append([(f' {mark}  ', f'bold {color}'), (pad(c.name, 12), TEXT),
                         (c.detail, color if c.level != 'ok' else DIM)])
        rows.append([])
        if plan.blocked:
            rows.append([('不能燒錄，已經擋下來了。沒有動到裝置。', f'bold {RED}')])
        elif plan.warned:
            rows.append([('有要注意的地方，確定要燒再按開始。', f'bold {AMBER}')])
        else:
            rows.append([('全部通過。', f'bold {GREEN}')])
        self.query_one('#checks', Static).update(lines(*rows))
        go = self.query_one('#go', Button)
        go.disabled = plan.blocked
        if plan.warned:
            go.variant = 'warning'
        (self.query_one('#no') if plan.blocked or plan.warned else go).focus()

    @on(Button.Pressed)
    def pressed(self, event):
        if event.button.id == 'go':
            self.app.push_screen(FlashScreen(plan=self.plan))
        else:
            self.app.pop_screen()

    def action_back(self):
        self.app.pop_screen()


# ---------------------------------------------------------------- 5 燒錄


class FlashScreen(Base):
    STEP = 4
    HINT = '燒錄中，請不要拔線'
    MARK = {'wait': ('·', DIM), 'write': ('▸', GREEN), 'verify': ('▸', BLUE), 'done': ('✓', GREEN),
            'same': ('✓', GREEN), 'fail': ('✗', RED)}
    WORD = {'wait': '等待', 'verify': '驗證', 'done': '完成', 'same': '內容相同，略過', 'fail': '失敗'}

    def __init__(self, plan=None, switch=None):
        super().__init__()
        self.plan, self.switch = plan, switch
        self.previous = None  # 出問題時切回去的槽
        names = [s.name for s in plan.steps] if plan else ['切換開機']
        self.rows = [[n, 'wait', 0.0, 0.0] for n in names] + [['開機驗證', 'wait', 0.0, 0.0]]
        self.sizes = [len(s.data) for s in plan.steps] if plan else [0]
        self.note, self.started, self.tick = '', time.monotonic(), 0

    def body(self):
        title = f'{model_name(self.plan.firmware.model)} {self.plan.firmware.version}' if self.plan else self.switch.title
        yield Static(Text(title, f'bold {TEXT}'), classes='heading')
        yield Static('', id='progress')
        yield Static('', id='note')

    def ready(self):
        self.app.busy = True
        self.previous = self.plan.previous if self.plan else self.app.session.state.active
        self.set_interval(0.1, self.draw)
        self.run_job()

    def draw(self):
        self.tick += 1
        out = []
        for i, (name, state, frac, _) in enumerate(self.rows):
            mark, color = self.MARK[state]
            busy = state in ('write', 'verify')
            if busy:
                mark = SPIN[self.tick % len(SPIN)]
            row = Text(f' {mark}  ', f'bold {color}')
            row.append(pad(name, 12), TEXT if state != 'wait' else DIM)
            if i < len(self.sizes):
                row.append_text(bar(1.0 if state in ('done', 'same', 'verify') else frac, 30, color))
                row.append(f'  {self.WORD.get(state) or f"{frac:4.0%}"}', color)
            else:
                row.append(self.note if busy else self.WORD.get(state, ''), color)
            out.append(row)
        text = Text('\n\n').join(out)
        self.query_one('#progress', Static).update(text)
        left = time.monotonic() - self.started
        safe = '現在的系統沒有動到，中途斷電也能開機' if self.plan is None or self.plan.ab else '重寫整套系統，中途斷電要重新燒'
        self.query_one('#note', Static).update(Text(f'{left:4.0f} 秒    {safe}', DIM))

    def report(self, i, state, fraction=0.0):
        self.rows[i][1], self.rows[i][2] = state, fraction

    @work(thread=True, exclusive=True)
    def run_job(self):
        s, boot = self.app.session, len(self.rows) - 1
        result, rolled = None, False
        try:
            if self.plan:
                s.flash(self.plan, self.report)
            else:
                self.report(0, 'write')
                s.switch(self.switch)
                self.report(0, 'done', 1.0)
            expect = self.plan.firmware.release if self.plan else self.switch.release
            self.report(boot, 'verify')
            self.note = '等待開機'
            result = s.boot(expect.model if expect else (self.plan.firmware.model if self.plan else None),
                            expect.version if expect else None, tick=lambda t: setattr(self, 'note', t))
            self.report(boot, 'fail' if result.ok is False else 'done')
            if result.ok is False and self.previous:
                self.note = '開不起來，切回原本的系統'
                self.report(boot, 'verify')
                rolled = s.roll_back(self.previous)
                if rolled:
                    back = s.boot(tick=lambda t: None, seconds=15)
                    rolled = back.ok is not False
            outcome = ('pass' if result.ok else 'unsure' if result.ok is None else 'fail', result.detail, '', rolled)
        except DeviceError as e:
            outcome = ('fail', str(e), e.hint, False)
        except Exception as e:
            outcome = ('fail', f'{type(e).__name__}：{e}', '', False)
        finally:
            s.close(reset=True)  # 失敗時也讓裝置回去開原本的系統
            self.app.busy = False
        self.ui(self.app.switch_screen, ResultScreen(*outcome, took=time.monotonic() - self.started,
                                                     safe=not self.plan or self.plan.ab))


# ---------------------------------------------------------------- 6 完成


class ResultScreen(Base):
    STEP = 5
    HINT = 'Enter 下一台   Q 離開'
    BINDINGS = [Binding('enter', 'next', show=False)]
    BANNER = {'pass': (GREEN, ['█▀█ ▄▀█ █▀ █▀', '█▀▀ █▀█ ▄█ ▄█']),
              'fail': (RED, ['█▀▀ ▄▀█ █ █  ', '█▀  █▀█ █ █▄▄']),
              'unsure': (AMBER, ['█▀▄ █▀█ █▄ █ █▀▀', '█▄▀ █▄█ █ ▀█ ██▄'])}

    def __init__(self, kind, detail, hint='', rolled=False, took=0.0, safe=True):
        super().__init__()
        self.kind, self.detail, self.tip, self.rolled = kind, detail, hint, rolled
        self.took, self.safe = took, safe

    def step_color(self):
        return self.BANNER[self.kind][0]

    def body(self):
        color, art = self.BANNER[self.kind]
        banner = Text('\n'.join(art), f'bold {color}', justify='center')
        box = Static(banner, id='banner')
        box.styles.border = ('heavy', color)
        yield box
        rows = [[(self.detail, f'bold {TEXT}')]]
        if self.rolled:
            rows.append([('已自動切回原本的系統，裝置可以照常使用。', GREEN)])
        elif self.kind == 'fail':
            if self.tip:
                rows.append([(self.tip, TEXT)])
            rows.append([('原本的系統還在，裝置重新上電就能照常使用。' if self.safe else '再燒一次就好，燒錄功能不會壞。', DIM)])
        elif self.kind == 'unsure':
            rows.append([('已經寫好並驗證過內容，請看裝置是不是正常。', DIM)])
        rows.append([(f'用了 {self.took:.0f} 秒', DIM)])
        text = lines(*rows)
        text.justify = 'center'
        yield Static(text, id='outcome')

    def ready(self):
        self.app.bell()
        self.port = self.app.session.port if self.app.session else None
        self.set_interval(0.8, self.watch_cable)

    @work(thread=True, exclusive=True, group='cable')
    def watch_cable(self):
        if self.port and all(p.device != self.port for p in self.app.list_ports()):
            self.ui(self.app.restart)

    def action_next(self):
        self.app.restart(skip=True)


# ---------------------------------------------------------------- 程式


class RecoveryApp(App):
    TITLE = 'ExpTech Recovery'
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [Binding('ctrl+q', 'leave', show=False, priority=True),
                Binding('ctrl+c', 'leave', show=False, priority=True)]
    CSS = f'''
    Screen {{ background: $background; color: $foreground; }}
    * {{ scrollbar-color: {LINE}; scrollbar-color-hover: #3a4858; scrollbar-color-active: #3a4858;
        scrollbar-background: $background; scrollbar-size-vertical: 1; }}
    #top {{ height: 1; margin: 1 3 0 3; }}
    #brand {{ width: 1fr; }}
    #who {{ width: auto; }}
    #stepper {{ height: 1; margin: 1 3 0 3; text-align: center; }}
    #body {{ width: 100%; height: 1fr; align: center middle; }}
    #column {{ width: 100%; max-width: 104; height: auto; max-height: 100%; padding: 0 3; }}
    #hint {{ height: 1; margin: 0 3 1 3; text-align: center; }}
    .heading {{ margin: 0 0 1 1; }}
    Menu {{ background: transparent; border: round {LINE}; padding: 0 1; height: auto; max-height: 100%; }}
    Menu:focus {{ border: round {GREEN}; }}
    Menu > .option-list--option-highlighted {{ background: {LINE}; }}
    Menu:focus > .option-list--option-highlighted {{ background: #1d4a33; }}
    Menu > .option-list--option {{ padding: 0 1; }}
    #board {{ height: 4; width: 100%; content-align: center middle; margin-bottom: 1; }}
    #status {{ height: auto; width: 100%; text-align: center; }}
    #ports {{ margin: 1 12 0 12; max-height: 8; }}
    DeviceScreen #column {{ height: 100%; padding: 1 3; }}
    #split {{ height: 100%; }}
    #card {{ width: 3fr; border: round {LINE}; padding: 0 2; margin-right: 1; }}
    #card-text {{ height: auto; }}
    #actions {{ width: 2fr; height: 100%; }}
    VersionScreen #column {{ height: 100%; padding: 1 3; }}
    #versions {{ height: 1fr; }}
    #checks, #progress {{ border: round {LINE}; padding: 1 2; height: auto; }}
    #note {{ margin: 1 1 0 1; }}
    #buttons {{ height: 3; margin-top: 1; align: right middle; }}
    Button {{ margin-left: 2; min-width: 16; border: none; height: 3; content-align: center middle;
             background: {LINE}; color: {TEXT}; text-style: none; }}
    Button:hover {{ background: #3a4858; }}
    Button:focus {{ background: {GREEN}; color: #0b0f14; text-style: bold; }}
    Button.-warning:focus {{ background: {AMBER}; }}
    Button.-error:focus {{ background: {RED}; }}
    Button:disabled {{ color: {DIM}; text-opacity: 60%; }}
    #banner {{ height: 6; content-align: center middle; margin: 0 8; }}
    #outcome {{ width: 100%; margin-top: 1; text-align: center; }}
    Dialog {{ align: center middle; background: #000000 60%; }}
    #dialog {{ width: 66; max-width: 92%; height: auto; max-height: 90%; background: $surface; padding: 1 2; }}
    #dialog-text {{ margin: 1 0; }}
    '''

    def __init__(self, source=None, session_factory=device.Session, list_ports=device.list_ports, update_error=''):
        super().__init__()
        self.source, self.session_factory, self.list_ports = source, session_factory, list_ports
        self.session = self.catalog = self.manual_model = None
        self.catalog_error, self.busy = '', False
        self.update_error = update_error  # 剛才更新失敗的原因；有的話這次就不再試
        self.checking = bool(update.program()) and not update_error  # 檢查完才連裝置，免得連到一半要重開
        self.newer, self.updating = None, False

    @property
    def model(self):
        return self.manual_model or (self.session.hardware.model if self.session else None)

    def on_mount(self):
        self.register_theme(THEME)
        self.theme = 'recovery'
        self.push_screen(ConnectScreen())
        if self.checking:
            self.set_timer(3, self.checked)  # 網路慢就先讓人用，晚到的結果等這台燒完再更新
            self.check_update()
        elif self.update_error:
            self.updated(self.update_error)

    @work(thread=True)
    def check_update(self):
        worker, newer = get_current_worker(), None
        try:
            newer = update.check(timeout=5)
        except UpdateError:
            pass  # 沒網路也要能燒錄，不用吵使用者
        if not worker.is_cancelled:
            self.call_from_thread(self.checked, newer)

    def checked(self, newer=None):
        self.checking, self.newer = False, newer or self.newer

    def start_update(self):
        """有新版就開始更新，回傳有沒有開始。只在等待裝置時呼叫，不會打斷燒錄"""
        if not self.newer or not update.alone():
            return False
        new, self.newer, self.updating = self.newer, None, True  # 失敗了就先用現在的版本，下次打開再試
        self.push_screen(Updating(new), self.updated)
        return True

    def updated(self, error):
        self.updating = False
        if error:
            self.notify(f'{error}\n先用目前的版本。', title='工具更新失敗', severity='warning', timeout=10)

    def load_catalog(self):
        if self.catalog and not self.catalog.offline:
            return
        try:
            self.catalog, self.catalog_error = catalog.load(self.source), ''
        except (CatalogError, OSError, ValueError) as e:
            self.catalog_error = str(e)

    def connected(self, session):
        self.session, self.manual_model = session, None
        self.switch_screen(DeviceScreen())

    def restart(self, skip=False):
        """回到等待裝置。skip：現在插著的這台不要自動連"""
        port = self.session.port if self.session else None
        if self.session:
            self.session.close(reset=True)
        self.session = self.manual_model = None
        while len(self.screen_stack) > 2:
            self.pop_screen()
        self.switch_screen(ConnectScreen(skip={port} if skip and port else ()))

    def action_leave(self):
        if self.busy:
            self.notify('等它做完再離開，現在中斷可能要重燒。', title='還在寫入', severity='warning')
            return
        if self.session:
            self.session.close(reset=True)  # 不然裝置會停在下載模式
        self.exit()


def run(source=None):
    error = ''
    while True:
        app = RecoveryApp(source, update_error=error)
        try:
            new = app.run()
        finally:
            if app.session:  # 介面當掉時也不要把裝置留在下載模式
                app.session.close(reset=True)
        if not new:
            return
        try:
            update.apply(new)
        except UpdateError as e:
            error = str(e)  # 換不掉就用原本的版本再開一次
        else:
            update.restart(sys.argv[1:])
