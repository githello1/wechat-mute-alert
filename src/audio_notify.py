# -*- coding: utf-8 -*-
"""
WeChatMuteAlert —— 静音环境下的微信 / 企业微信新消息强提醒

原理：
    微信收到他人消息时会渲染提示音，其 Windows 音频会话随之变为 Active。
    本工具轮询音频会话，发现目标进程开始发声即弹出置顶红色横幅。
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
POLL_SECONDS = 0.5     # 会话轮询间隔（提示音持续 1~2 秒，不会漏）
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


# ==================== 会话采集 ====================


def active_targets():
    """返回当前 Active 的目标进程名集合"""
    out = set()
    try:
        for s in AudioUtilities.GetAllSessions():
            # State==1 即 Active 正在渲染；s.Process 可能为 None（系统会话）
            if s.State == 1 and s.Process is not None:
                name = s.Process.name()
                if name in TARGETS:
                    out.add(name)
    except Exception as e:
        log('session enum error: %r' % e)
    return out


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
notify_queue = queue.Queue()  # 后台轮询线程 -> UI 线程（元素为横幅文案）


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
        self.destroy()  # 关窗口，daemon 轮询线程随之结束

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


# ==================== 后台轮询线程 ====================


def poll_loop():
    """后台线程：轮询音频会话，目标进程开始发声即投递提醒事件"""
    # COM 有线程隔离：后台线程用 COM 前必须初始化，否则每次枚举都报
    # "尚未调用 CoInitialize"（修复该错误刷爆日志且无法枚举会话的问题）
    import comtypes
    try:
        comtypes.CoInitialize()
    except Exception as e:
        log('CoInitialize failed: %r' % e)
    prev = set()
    last_notify = {}
    log('monitoring started: %s' % ', '.join(sorted(TARGETS)))
    # 心跳与资源采样：psutil（pycaw 自带依赖）取本进程 RSS/CPU/线程数，
    # 每 5 分钟一条，诊断"何时死/资源异常"的关键指标
    import psutil
    proc = psutil.Process()
    proc.cpu_percent(interval=None)  # 首次调用仅初始化基准，不阻塞
    last_beat = 0.0
    while True:
        try:
            now = time.time()
            t0 = now  # 本轮开始时刻，算单轮耗时
            cur = active_targets()
            elapsed = time.time() - t0  # 单轮耗时
            if elapsed > 1.0:  # 正常应 <50ms；>1s 说明系统卡或 COM 阻塞
                log('slow poll: %.2fs' % elapsed)
            if now - last_beat >= HEARTBEAT_SECONDS:  # 到心跳周期
                last_beat = now
                try:
                    log('alive: up=%dmin rss=%.1fMB cpu=%.1f%% threads=%d' % (
                        int((now - START_TS) // 60),
                        proc.memory_info().rss / 1048576,
                        proc.cpu_percent(interval=None),
                        proc.num_threads()))
                except Exception:
                    log('alive: up=%dmin' % int((now - START_TS) // 60))
            for name in sorted(cur - prev):        # 新出现 = 开始发声
                log('session start: %s' % name)
                if fg_title() == FG_TITLES[name]:  # 正在使用该软件
                    continue
                if now - last_notify.get(name, 0) > DEBOUNCE_SECONDS:
                    last_notify[name] = now
                    notify_queue.put(TARGETS[name])
                    log('notify: %s' % name)
            for name in sorted(prev - cur):        # 消失 = 停止发声
                log('session stop: %s' % name)
            prev = cur
            time.sleep(POLL_SECONDS)
        except Exception as e:
            log('poll error: %r' % e)
            time.sleep(1)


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
    threading.Thread(target=poll_loop, daemon=True).start()
    app.mainloop()


if __name__ == '__main__':
    try:
        main()
    except Exception:
        import traceback
        log('fatal:\n' + traceback.format_exc())
        raise
