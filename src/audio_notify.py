# -*- coding: utf-8 -*-
"""
WeChatMuteAlert —— 静音环境下的微信 / 企业微信新消息强提醒

原理：
    微信收到他人消息时会渲染提示音，其 Windows 音频会话随之变为 Active。
    本工具监听音频会话状态变化事件（IAudioSessionEvents 回调），
    目标进程开始发声即弹出置顶红色横幅，无需轮询、不漏短提示音。
    不读消息内容、不注入微信进程、不依赖微信版本。

界面：
    双击运行后出现一个小状态窗（最小化后在任务栏），
    可"隐藏到托盘"常驻；停止方式：窗口按钮 / 托盘右键菜单 / 关闭窗口。

用法：
    双击打包后的 exe，或安装依赖后运行：python audio_notify.py

依赖：pycaw、pystray（pip install pycaw pystray）
"""

import os
import sys

# 音频会话事件回调要求 COM 以 MTA 模式运行；必须在 comtypes/pycaw 导入前声明
sys.coinit_flags = 0

# PyInstaller --noconsole 打包后 stdout/stderr 为 None，print 会抛异常，先接管
if sys.stdout is None:
    sys.stdout = open(os.devnull, 'w')
if sys.stderr is None:
    sys.stderr = open(os.devnull, 'w')

import time
import queue
import threading
import ctypes
import tkinter as tk
from tkinter import ttk, Toplevel

from pycaw.pycaw import AudioUtilities
from pycaw import callbacks

user32 = ctypes.windll.user32

# ==================== 配置 ====================
# 目标进程 -> 横幅文案。拓展其他 IM 只需加一行；进程名可用 SoundProbe 查。
TARGETS = {
    'Weixin.exe': '  微信有新消息  ',
    'WXWork.exe': '  企业微信有新消息  ',
}
# 进程 -> 主窗口标题。前台标题匹配时说明用户正在使用，不提醒、横幅收起。
FG_TITLES = {
    'Weixin.exe': '微信',
    'WXWork.exe': '企业微信',
}
DEBOUNCE_SECONDS = 10  # 同一进程两次提醒最小间隔，防止连发消息刷屏
BANNER_ROUNDS = 1     # 每次提醒连续弹几轮横幅
BANNER_MS = 60000       # 每轮横幅持续毫秒数
POLL_SECONDS = 0.5     # 保活循环间隔（事件由 COM 主动推送，无需快速轮询）
HEARTBEAT_SECONDS = 300  # 心跳周期：诊断"何时死/资源状况"用
__VERSION__ = '1.0.0'    # 版本号：多机排查时对得上号
START_TS = time.time()   # 本次启动时间戳（算运行时长）

# ==================== 日志 ====================


def app_dir():
    """可执行文件所在目录：脚本运行取 __file__，exe 运行取 sys.executable"""
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _open_log():
    try:
        return open(os.path.join(app_dir(), 'mute_alert.log'), 'a', encoding='utf-8')
    except OSError:
        return open(os.devnull, 'w')


_logf = _open_log()
# 日志状态：same/at 用于同消息防刷屏；writes 用于轮转节流计数
_log_stat = {'same': None, 'at': 0.0, 'writes': 0}


def _rotate_log():
    """日志超 1MB 轮转为 .old（只保留一代），总量封顶约 2MB"""
    global _logf
    try:
        if os.fstat(_logf.fileno()).st_size <= 1024 * 1024:
            return  # 未超限，不动
        _logf.close()  # 先关再改名（Windows 下占用中改不了名）
        os.replace(os.path.join(app_dir(), 'mute_alert.log'),
                   os.path.join(app_dir(), 'mute_alert.log.old'))
        _logf = _open_log()  # 重新开新文件
        _enable_fault_handler()  # faulthandler 重挂到新文件（旧句柄已关）
    except OSError:
        pass  # 轮转失败不致命，继续用原文件


# faulthandler：硬崩溃（内存越界等 C 层错误）时自动把堆栈写进日志，
# 是诊断"闪退"的关键：进程被杀才会在日志上真正毫无痕迹
import faulthandler


def _enable_fault_handler():
    """把 faulthandler 输出挂到当前日志文件（可重复调用，轮转后重挂）"""
    try:
        faulthandler.disable()  # 先解除旧挂接
        faulthandler.enable(file=_logf)
    except Exception:
        pass  # 挂接失败不影响主功能


def log(msg):
    """带时间戳写日志；同一消息 60 秒内只记第一条，防错误刷屏"""
    now = time.time()
    if msg == _log_stat['same'] and now - _log_stat['at'] < 60:
        return  # 重复消息抑制：不写盘
    _log_stat['same'] = msg  # 记住本条内容与时刻
    _log_stat['at'] = now
    line = '[%s] %s' % (time.strftime('%H:%M:%S'), msg)
    try:
        _logf.write(line + '\n')
        _logf.flush()
        _log_stat['writes'] += 1
        if _log_stat['writes'] % 128 == 0:  # 每 128 次查一次体积
            _rotate_log()
    except OSError:
        pass


# ==================== 事件监听（取代轮询） ====================
# 方案：注册 IAudioSessionEvents / IAudioSessionNotification 回调，
# 由系统在会话状态变化时主动通知，漏检窗口从"0.5s 采样周期"降到毫秒级。

last_notify = {}  # 进程名 -> 上次提醒时刻，10s 去抖


def handle_sound_start(name):
    """目标进程开始发声（事件入口）：去抖 + 前台判断 + 投队列"""
    if fg_title() == FG_TITLES.get(name):  # 正在使用该软件，不提醒
        return
    now = time.time()
    if now - last_notify.get(name, 0) > DEBOUNCE_SECONDS:
        last_notify[name] = now
        notify_queue.put(TARGETS[name])
        log('notify: %s' % name)


class SessionEvents(callbacks.AudioSessionEvents):
    """单个会话的状态监听：只在 Inactive -> Active 上升沿触发提醒"""

    def __init__(self, pid, name):
        super().__init__()
        self.pid = pid
        self.name = name
        self.was_active = False

    def on_state_changed(self, new_state, new_state_id):
        if new_state_id == 2:  # Expired：会话结束，留痕
            log('session expired: %s' % self.name)
            self.was_active = False
            return
        active = new_state_id == 1
        if active and not self.was_active:
            log('session active: %s' % self.name)
            handle_sound_start(self.name)
        elif self.was_active and not active:
            log('session inactive: %s' % self.name)
        self.was_active = active


class SessionNotif(callbacks.AudioSessionNotification):
    """会话管理器级通知：新会话创建时，命中 TARGETS 才注册状态监听"""

    def on_session_created(self, new_session):
        try:
            ev = _register_session(new_session)
            if ev is not None:
                # 注册后立即补查一次状态，防"创建即 Active"的窗口期漏检
                try:
                    if new_session.State == 1:
                        handle_sound_start(ev.name)
                except Exception:
                    pass
        except Exception as e:
            log('on session created error: %r' % e)


_EVENTS = []  # 持有回调引用，防 comtypes COMObject 被 GC 导致事件失效


def _register_session(sess):
    """会话命中 TARGETS 则注册状态监听；返回 SessionEvents 或 None"""
    try:
        pid = sess.ProcessId
    except Exception:
        return None
    try:
        proc_obj = sess.Process
        if proc_obj is None:
            return None
        name = proc_obj.name()
    except Exception:
        return None
    if name not in TARGETS:
        return None
    ev = SessionEvents(pid=pid, name=name)
    try:
        sess.register_notification(ev)
    except Exception as e:
        log('register session events failed: %r' % e)
        return None
    _EVENTS.append(ev)
    log('watch session: %s pid=%d' % (name, pid))
    return ev


def fg_title():
    """当前前台窗口标题"""
    hwnd = user32.GetForegroundWindow()
    n = user32.GetWindowTextLengthW(hwnd)
    if n:
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value
    return ''


# ==================== 状态窗 + 横幅 ====================
notify_queue = queue.Queue()  # 后台监听线程 -> UI 线程（元素为横幅文案）


def _make_tray_image():
    """用 PIL 画一个红点托盘图标，免带外部图片文件"""
    from PIL import Image, ImageDraw
    img = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((8, 8, 56, 56), fill='#C0392B')
    d.ellipse((26, 26, 38, 38), fill='white')
    return img


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('微信静音提醒 - 运行中')
        self.geometry('300x150')
        self.resizable(False, False)

        ttk.Style(self).theme_use('vista')  # Windows 原生观感

        box = ttk.Frame(self, padding=14)
        box.pack(fill='both', expand=True)

        self.status = ttk.Label(box, text='● 监控运行中：微信 / 企业微信')
        self.status.pack(anchor='w')

        ttk.Label(box, foreground='#666666',
                  text='来新消息时弹红色横幅\n打开微信后横幅自动收起'
                  ).pack(anchor='w', pady=(4, 8))

        row = ttk.Frame(box)
        row.pack(fill='x')
        ttk.Button(row, text='隐藏到托盘', command=self.hide_to_tray).pack(side='left')
        ttk.Button(row, text='停止并退出', command=self.quit_app).pack(side='right')

        # 集合登记所有在屏横幅：目标软件到前台时全部收起，多横幅不残留
        self.tops = set()
        # 待执行的横幅轮次定时器：前台打断时统一取消，防"关掉目标软件后横幅又弹"
        self._round_timers = set()

        # 点窗口 X = 隐藏到托盘（防误退，真正退出走按钮/托盘菜单）
        self.protocol('WM_DELETE_WINDOW', self.hide_to_tray)

        self.icon = None
        self._first_hide = True
        try:
            self._setup_tray()
        except Exception as e:  # 无 pystray 环境兜底：只能窗口方式
            log('tray unavailable: %r' % e)
            self.protocol('WM_DELETE_WINDOW', self.quit_app)

        self.after(300, self._pump)

    # ---------- 托盘 ----------
    def _setup_tray(self):
        import pystray
        menu = pystray.Menu(
            pystray.MenuItem('显示主窗口', self._tray_show, default=True),  # 双击图标触发
            pystray.MenuItem('停止并退出', self._tray_quit),
        )
        self.icon = pystray.Icon(
            'WeChatMuteAlert', _make_tray_image(),
            '微信静音提醒（运行中）', menu)
        self.icon.run_detached()  # 托盘自带后台线程

    def hide_to_tray(self):
        self.withdraw()  # 隐藏主窗口
        if self.icon is not None and self._first_hide:
            self._first_hide = False
            try:
                self.icon.notify('程序仍在托盘运行，右键托盘图标可退出',
                                 '微信静音提醒')
            except Exception:
                pass

    def _tray_show(self, *a):
        # 托盘线程回调：经 after 切回 UI 线程操作窗口
        self.after(0, self.deiconify)

    def _tray_quit(self, *a):
        self.after(0, self.quit_app)

    # ---------- 生命周期 ----------
    def quit_app(self):
        log('exit by user')
        try:
            if self.icon is not None:
                self.icon.stop()  # 停托盘
        except Exception:
            pass
        self.destroy()  # 关窗口，daemon 监听线程随之结束

    # ---------- 横幅 ----------
    def _cancel_rounds(self):
        """取消所有待执行的横幅轮次定时器（目标软件回前台后不再续弹）"""
        n = len(self._round_timers)
        for tid in self._round_timers:
            try:
                self.after_cancel(tid)
            except Exception:
                pass
        self._round_timers.clear()
        if n:
            log('banner rounds cancelled: %d (target foreground)' % n)

    def _show_one(self, remaining, text):
        if fg_title() in FG_TITLES.values():  # 正在使用目标软件，断链不弹
            self._cancel_rounds()  # 关键修复：取消后续轮次，防"关掉目标后横幅又弹"
            return
        top = Toplevel(self)
        top.overrideredirect(True)
        top.attributes('-topmost', True)
        top.configure(bg='#C0392B')
        ttk_style = ttk.Style(top)
        ttk_style.configure('Banner.TLabel', background='#C0392B',
                            foreground='white',
                            font=('Microsoft YaHei', 22, 'bold'))
        ttk.Label(top, text=text, style='Banner.TLabel',
                  padding=(30, 16)).pack()
        top.update_idletasks()
        w, sw = top.winfo_width(), top.winfo_screenwidth()
        top.geometry('+%d+40' % ((sw - w) // 2))
        self.tops.add(top)
        log('banner show: %r active=%d' % (text.strip(), len(self.tops)))

        def _cleanup(t=top):  # 默认参数捕获当前横幅，防闭包漂移
            self.tops.discard(t)
            try:
                t.destroy()
            except Exception:
                pass
        top.after(BANNER_MS, _cleanup)
        if remaining > 1:
            # 注册下一轮定时器，便于"目标软件回前台"时统一取消（防关掉后横幅又弹）
            holder = {}

            def _next_round():
                self._round_timers.discard(holder['tid'])
                self._show_one(remaining - 1, text)

            holder['tid'] = self.after(BANNER_MS, _next_round)
            self._round_timers.add(holder['tid'])

    def _pump(self):
        """300ms 巡检：目标到前台收起全部横幅 + 消费新事件"""
        try:
            if self.tops and fg_title() in FG_TITLES.values():
                log('banner collapse: %d collapsed (target foreground)'
                    % len(self.tops))
                self._cancel_rounds()  # 关键修复：取消剩余轮次，防"关掉目标后横幅又弹"
                for t in list(self.tops):
                    try:
                        t.destroy()
                    except Exception:
                        pass
                self.tops.clear()
            try:
                while True:
                    text = notify_queue.get_nowait()
                    self._show_one(BANNER_ROUNDS, text)
            except queue.Empty:
                pass
        except Exception as e:
            log('pump error: %r' % e)
        self.after(300, self._pump)


# ==================== 后台监听线程（事件驱动） ====================


def listen_loop():
    """后台线程：监听音频会话状态变化事件（取代轮询，不漏短提示音）"""
    import comtypes
    # 必须用 MTA 初始化（CoInitializeEx 无参时读 sys.coinit_flags=0）；
    # 不能调 CoInitialize()，它硬编码 STA，事件回调在 STA 线程上无法派发
    try:
        comtypes.CoInitializeEx()
    except Exception as e:
        log('CoInitializeEx failed: %r' % e)

    import psutil
    proc = psutil.Process()
    proc.cpu_percent(interval=None)  # 首次调用仅初始化基准，不阻塞

    log('monitoring started (event-driven): %s' % ', '.join(sorted(TARGETS)))
    mgr = AudioUtilities.GetAudioSessionManager()
    if mgr is None:
        log('session manager unavailable')
        return

    notifier = SessionNotif()
    try:
        mgr.RegisterSessionNotification(notifier)
        _EVENTS.append(notifier)
    except Exception as e:
        log('register session notification failed: %r' % e)
    # 关键：必须先调用一次 GetSessionEnumerator，否则 on_session_created 不触发
    try:
        mgr.GetSessionEnumerator()
    except Exception as e:
        log('get session enumerator failed: %r' % e)

    # 基线：为启动前就已存在且命中 TARGETS 的会话注册状态监听
    try:
        for s in AudioUtilities.GetAllSessions():
            _register_session(s)
    except Exception as e:
        log('baseline session scan error: %r' % e)

    # 保活循环：事件由 COM 主动推送，这里只负责线程存活 + 心跳诊断
    last_beat = time.time()
    while True:
        try:
            now = time.time()
            if now - last_beat >= HEARTBEAT_SECONDS:
                last_beat = now
                try:
                    log('alive: up=%dmin rss=%.1fMB cpu=%.1f%% threads=%d' % (
                        int((now - START_TS) // 60),
                        proc.memory_info().rss / 1048576,
                        proc.cpu_percent(interval=None),
                        proc.num_threads()))
                except Exception:
                    log('alive: up=%dmin' % int((now - START_TS) // 60))
        except Exception as e:
            log('beat error: %r' % e)
        time.sleep(POLL_SECONDS)


# ==================== 单实例与入口 ====================
_MUTEX = None  # 模块级持有互斥量句柄，防被回收导致锁失效


def ensure_single_instance():
    """命名互斥量防重复启动：Windows 标准做法，无残留文件问题。
    第二次启动时弹系统提示框并退出。"""
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)  # use_last_error 才能取错误码
    handle = k32.CreateMutexW(None, False, 'WeChatMuteAlert_SingleInstance')
    if ctypes.get_last_error() == 183:  # 183 = ERROR_ALREADY_EXISTS，已有实例
        log('second instance blocked')  # 留痕在第二个实例的日志里
        user32.MessageBoxW(
            None,
            'WeChatMuteAlert 已在运行。\n请在系统托盘找图标（可能收在“^”溢出区），\n右键它可停止并退出。',
            '微信静音提醒', 0x40)  # 0x40 = MB_ICONINFORMATION 信息图标
        sys.exit(0)  # 第二个实例直接退出
    return handle  # 返回句柄给调用方长期持有


def main():
    global _MUTEX
    _MUTEX = ensure_single_instance()  # 防重复启动（先于一切）
    # 启动行带版本/PID/模式：多机排查对得上号
    log('startup: v%s pid=%d frozen=%s' % (
        __VERSION__, os.getpid(), getattr(sys, 'frozen', False)))
    _enable_fault_handler()  # 硬崩溃自动留堆栈
    app = App()
    threading.Thread(target=listen_loop, daemon=True).start()
    app.mainloop()


if __name__ == '__main__':
    try:
        main()
    except Exception:
        import traceback
        log('fatal:\n' + traceback.format_exc())
        raise
