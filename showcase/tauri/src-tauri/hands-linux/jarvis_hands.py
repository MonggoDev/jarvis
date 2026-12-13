#!/usr/bin/env python3
# Hands helper for Jarvis on Linux, the twin of hands/main.swift (macOS) and hands-win (Windows): lets the agent list
# windows, read an app's controls and work them. Same commands, same JSON: one command per run, one JSON object on
# stdout, live progress as "@"-prefixed JSON lines on stderr.
#
#   jarvis-hands windows                      visible windows, front to back
#   jarvis-hands front                        the app and window title in front
#   jarvis-hands locate front|app:<name>|window:<id>|screen
#   jarvis-hands ui front|app:<name>|window:<id> [controls]
#   jarvis-hands locate-control <target> <id>
#   jarvis-hands find-text <target> <text> [scroll]
#   jarvis-hands ocr-find <target> <text> [all]
#   jarvis-hands refine '[[x,y,w,h],…]' [window:<id>]
#   jarvis-hands act <json>                   {"app":"Dolphin","steps":[{"do":"click_text","text":"Downloads"}]}
#   jarvis-hands --self-test                  the logic checks (no desktop needed)
#
# How it reaches the desktop:
# - Windows: KWin's scripting interface (KDE, on Wayland and X11), else the X server's EWMH list (other X11
#   desktops), else the accessibility tree's app frames (GNOME on Wayland: no positions).
# - Controls: AT-SPI, the Linux accessibility bus (python3-gi with Atspi 2.0). Presses, focus and text go through it
#   without the cursor wherever the app allows; it's switched on for the session when it's off.
# - Real clicks, keys, typing and scrolling: XTest on X11; on Wayland a virtual mouse and keyboard on /dev/uinput
#   (the user needs write access to it: the "input" or "uinput" group, or a udev rule).
# - Reading text off the screen: tesseract, on a screenshot from the X server, spectacle, grim or gnome-screenshot.
#
# Coordinates are desktop points (what KWin and the overlay use). Window ids are numbers: X11 window ids, or the
# first 52 bits of KWin's window UUID. trusted, guide, screencheck, capture and select answer "unsupported" here
# (Jarvis takes Linux screenshots itself).
import ctypes
import ctypes.util
import fcntl
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import warnings

warnings.filterwarnings("ignore")  # PyGObject's deprecation notes would mix into the progress lines

# Run from the AppImage, the environment points at the app's own bundled libraries, which the system's python3, its
# GObject bindings, tesseract and spectacle must not load: start again without them. PYTHONHOME is the caller's job
# (the sidecar's cleanEnv in tools.mjs): with it pointing into the bundle, python3 dies before this line runs.
if os.environ.get("APPDIR") and not os.environ.get("JARVIS_HANDS_CLEAN"):
    _appdir = os.environ["APPDIR"]
    _env = {"JARVIS_HANDS_CLEAN": "1"}
    for _k, _v in os.environ.items():
        if _k in ("PYTHONHOME", "PYTHONPATH", "LD_PRELOAD"):
            continue
        if _appdir in _v and _k not in ("APPDIR", "APPIMAGE", "OWD", "ARGV0"):
            _v = os.pathsep.join(p for p in _v.split(os.pathsep) if _appdir not in p)
            if not _v:
                continue
        _env[_k] = _v
    _py = shutil.which("python3", path=_env.get("PATH")) or sys.executable
    os.execve(_py, [_py, os.path.abspath(__file__)] + sys.argv[1:], _env)


# ---------- output ----------

def out(v):
    try:
        give_back()
    except Exception:
        pass
    sys.stdout.write(json.dumps(v, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    os._exit(0)


def fail(msg, **extra):
    out({"ok": False, "error": msg, **extra})


def progress(v):
    try:
        sys.stderr.write("@" + json.dumps(v, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def ms(n):
    time.sleep(n / 1000.0)


# =====================================================================================================================
# Logic that touches no desktop: ported from hands-win/src/logic.rs (checked by --self-test)
# =====================================================================================================================

def r_max_x(r): return r[0] + r[2]
def r_max_y(r): return r[1] + r[3]
def r_mid(r): return (r[0] + r[2] / 2.0, r[1] + r[3] / 2.0)
def r_area(r): return max(0.0, r[2]) * max(0.0, r[3])
def r_contains(r, x, y): return r[0] <= x < r_max_x(r) and r[1] <= y < r_max_y(r)
def r_ints(r): return [int(v) for v in r]
def r_tenths(r): return [round(v * 10) / 10 for v in r]


def r_inter(a, b):
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(r_max_x(a), r_max_x(b)), min(r_max_y(a), r_max_y(b))
    return [x0, y0, x1 - x0, y1 - y0] if x1 > x0 and y1 > y0 else None


def r_union(a, b):
    x0, y0 = min(a[0], b[0]), min(a[1], b[1])
    return [x0, y0, max(r_max_x(a), r_max_x(b)) - x0, max(r_max_y(a), r_max_y(b)) - y0]


BROWSERS = {"chrome", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "brave", "brave-browser",
            "firefox", "firefox-esr", "opera", "vivaldi", "vivaldi-bin", "msedge", "microsoft-edge", "zen", "zen-bin",
            "librewolf", "waterfox", "floorp", "thorium", "epiphany", "falkon", "mullvadbrowser", "tor-browser"}


def is_browser(names):
    return any(n.lower() in BROWSERS for n in names if n)


def app_matches(app, names, want):
    """Fuzzy app match: "browser" finds a known browser; otherwise a case-insensitive match on the app's name or any
    of its program names ("dolphin", "org.kde.dolphin", "google-chrome")."""
    w = want.strip().lower()
    if w.endswith(".desktop"):
        w = w[:-8]
    if not w:
        return False
    if w in ("browser", "web browser", "my browser"):
        return is_browser(names)
    for a in [app] + list(names):
        a = (a or "").lower()
        if a and (a == w or w in a or a in w):
            return True
    return False


# Apps Jarvis may point at but never type or click in (by program name): typing into a terminal would run commands
# past every check, and the others hold passwords or security settings. The Linux twin of HANDS_OFF in
# hands/main.swift and hands_off in hands-win/src/logic.rs.
HANDS_OFF = {
    "konsole": "Konsole", "yakuake": "Yakuake", "gnome-terminal": "GNOME Terminal", "gnome-terminal-server": "GNOME Terminal",
    "kgx": "Console", "gnome-console": "Console", "ptyxis": "Ptyxis", "ptyxis-agent": "Ptyxis", "xterm": "XTerm", "uxterm": "XTerm",
    "alacritty": "Alacritty", "kitty": "kitty", "wezterm": "WezTerm", "wezterm-gui": "WezTerm", "foot": "foot", "footclient": "foot",
    "terminator": "Terminator", "tilix": "Tilix", "xfce4-terminal": "Xfce Terminal", "mate-terminal": "MATE Terminal",
    "lxterminal": "LXTerminal", "qterminal": "QTerminal", "terminology": "Terminology", "urxvt": "urxvt", "rxvt": "rxvt",
    "st": "st", "ghostty": "Ghostty", "warp": "Warp", "warp-terminal": "Warp", "tabby": "Tabby", "hyper": "Hyper", "guake": "Guake",
    "tilda": "Tilda", "cool-retro-term": "cool-retro-term", "blackbox": "Black Box", "contour": "Contour", "rio": "Rio",
    "deepin-terminal": "Deepin Terminal", "cosmic-term": "COSMIC Terminal", "sakura": "Sakura", "termite": "Termite",
    "keepassxc": "KeePassXC", "keepass": "KeePass", "1password": "1Password", "bitwarden": "Bitwarden", "seahorse": "Passwords and Keys",
    "kwalletmanager5": "KWallet Manager", "kwalletmanager": "KWallet Manager", "kwalletd5": "KWallet", "kwalletd6": "KWallet",
    "ksecretd": "KDE Wallet", "gcr-prompter": "the password prompt", "gcr-prompter4": "the password prompt",
    "polkit-kde-authentication-agent-1": "the admin password prompt", "polkit-gnome-authentication-agent-1": "the admin password prompt",
    "lxpolkit": "the admin password prompt", "polkit-mate-authentication-agent-1": "the admin password prompt",
    "pinentry": "the password prompt", "pinentry-qt": "the password prompt", "pinentry-gtk": "the password prompt",
    "pinentry-gnome3": "the password prompt", "ksshaskpass": "the password prompt", "ssh-askpass": "the password prompt",
    "systemsettings": "System Settings", "gnome-control-center": "Settings", "kcmshell6": "System Settings", "kcmshell5": "System Settings",
}


def hands_off(names):
    for n in names:
        n = (n or "").lower().strip()
        if not n:
            continue
        # "org.kde.konsole" and "com.mitchellh.ghostty": the last part is the program.
        for k in (n, n.rsplit(".", 1)[-1]):
            if k in HANDS_OFF:
                return HANDS_OFF[k]
    return None


def text_fold(s):
    return s.lower().replace("…", "...")


def fold(s):
    s = s.lower().replace("…", "...").replace("*", "").replace(":", "")
    return " ".join(s.split())


def _is_word(c):
    return c.isalnum() or c == "_"


_JOINERS = ".:/@\\"


def match_score(low, q):
    """0: the whole text; 1: a whole word or phrase in it; 2: only inside other words."""
    if low == q:
        return 0
    n = len(q)
    if n == 0 or n > len(low):
        return 2
    for i in range(len(low) - n + 1):
        if low[i:i + n] != q:
            continue
        before = i == 0 or not (_is_word(low[i - 1]) or low[i - 1] in _JOINERS)
        j = i + n
        after = j == len(low) or (not _is_word(low[j]) and not (low[j] in _JOINERS and j + 1 < len(low) and low[j + 1].isalnum()))
        if before and after:
            return 1
    return 2


MATCH_NAMES = ["exact", "word", "partial"]


def click_match(m):
    return m != "partial"


def whole_match(m, text, q):
    return m != "partial" or len(text) <= max(40, len(q) * 3)


# Kept in sync with RISKY_CLICK in sidecar/safety.mjs and risky_words in hands-win/src/logic.rs.
def _risky_words():
    v = ["delete", "remove", "erase", "destroy", "wipe", "reset", "deactivate", "unsubscribe", "pay", "purchase", "buy", "checkout", "check out",
         "send", "transfer", "withdraw", "uninstall", "empty trash", "discard", "sign out", "log out", "logout", "format", "revoke", "publish",
         "eliminar", "borrar", "pagar", "comprar", "enviar", "cerrar sesion", "cerrar sesión", "supprimer", "effacer", "payer", "acheter", "envoyer",
         "se deconnecter", "se déconnecter", "deconnexion", "déconnexion", "loschen", "löschen", "entfernen", "bezahlen", "kaufen", "senden",
         "abmelden", "excluir", "apagar", "terminar sessao", "terminar sessão", "elimina", "cancella", "paga", "acquista", "invia", "esci",
         "verwijderen", "betalen", "kopen", "verzenden", "uitloggen", "afmelden", "padam", "hapus", "bayar", "beli", "hantar", "kirim",
         "log keluar", "nyahlanggan"]
    v += ["close %saccount" % w for w in ("", "my ", "your ")]
    v += ["cancel %s%s" % (w, t) for w in ("", "my ", "your ", "the ") for t in ("subscription", "plan", "membership", "account", "order")]
    v += ["place %sorder" % w for w in ("", "the ", "your ")]
    v += ["confirm %s" % t for t in ("payment", "order", "purchase", "transfer")]
    return v


RISKY_WORDS = _risky_words()
RISKY_CJK = ["删除", "刪除", "移除", "清空", "支付", "付款", "购买", "購買", "发送", "發送", "退出登录", "登出", "注销", "削除", "消去", "支払", "購入",
             "送信", "ログアウト", "退会", "삭제", "결제", "구매", "전송", "보내기", "로그아웃"]


def risky(s):
    if any(w in s for w in RISKY_CJK):
        return True
    low = s.lower()
    for w in RISKY_WORDS:
        for m in re.finditer(re.escape(w), low):
            i, j = m.start(), m.end()
            if (i == 0 or not low[i - 1].isalpha()) and (j == len(low) or not low[j].isalpha()):
                return True
    return False


def react_waits(dos):
    reacts = ("click", "click_text", "press_button", "key", "click_at", "choose")
    return [i for i in range(1, len(dos)) if dos[i] == "wait" and dos[i - 1] in reacts]


def nearest_after(anchor, cands):
    """Of many matches (every post's "Reply"), the one that goes with the anchor: first at or below it, else above."""
    if not cands:
        return None
    below = [i for i, r in enumerate(cands) if r[1] >= anchor[1] - 4]
    if below:
        return min(below, key=lambda i: (cands[i][1] - anchor[1]) + abs(cands[i][0] - anchor[0]) * 0.2)
    return min(range(len(cands)), key=lambda i: anchor[1] - r_max_y(cands[i]))


def page_text(found, cap):
    """On-screen text lines (y, x, text), top to bottom, capped."""
    found = sorted(found, key=lambda f: (round(f[0] / 5), f[1]))
    out_, total = [], 0
    for k, (_, _, t) in enumerate(found):
        if total + len(t) > cap:
            out_.append("…(%d more lines further down this screen; read_window shows them all)" % (len(found) - k))
            break
        out_.append(t)
        total += len(t) + 1
    return out_


def offscreen_text(found, cap):
    lines = [t for _, t in sorted(found, key=lambda f: f[0])]
    if sum(len(l) + 1 for l in lines) <= cap:
        return lines
    head, tail, h, t = [], [], 0, 0
    for l in lines:
        if h + len(l) > cap // 2:
            break
        head.append(l)
        h += len(l) + 1
    for l in reversed(lines):
        if t + len(l) > cap // 2:
            break
        tail.insert(0, l)
        t += len(l) + 1
    mid = len(lines) - len(head) - len(tail)
    return head + ["…(%d more lines in between; point_at or click_text with their words scrolls there)" % mid] + tail


TYPED_UNCONFIRMED = "typed text, but couldn't confirm the field took it (check the screen)"


def type_verdict(before, now, text):
    if not now:
        return "unconfirmed"
    want = fold(text)[:40]
    if now == (before or "") and want not in fold(now):
        return "dropped"
    return "took"


def ocr_matches(words, q):
    """Where q is in one OCR'd line, given its words and their boxes [x, y, w, h]."""
    qs = q.strip()
    if not qs:
        return []
    if len(qs) == 1:
        res = []
        for t, r in words:
            if not t:
                continue
            cw = r[2] / len(t)
            for i, c in enumerate(t):
                if c == qs:
                    res.append([r[0] + cw * i, r[1], cw, r[3]])
        return res
    line, spans = "", []
    for t, _ in words:
        if line:
            line += " "
        s = len(line)
        line += t.lower()
        spans.append((s, len(line)))
    ql = qs.lower()
    res, i = [], 0
    while i + len(ql) <= len(line):
        end = i + len(ql)
        edge = lambda k: k < 0 or k >= len(line) or not line[k].isalnum()
        if line[i:end] == ql and edge(i - 1) and edge(end):
            box = None
            for (s, e), (_, r) in zip(spans, words):
                if s < end and e > i:
                    box = r if box is None else r_union(box, r)
            if box:
                res.append(box)
            i = end
        else:
            i += 1
    return res


# ---------- keys ----------

MOD_CTRL, MOD_SHIFT, MOD_ALT, MOD_SUPER = 1, 2, 4, 8

KEY_ALIAS = {
    "*": "shift+8", "multiply": "shift+8", "times": "shift+8", "+": "shift+=", "plus": "shift+=", "add": "shift+=",
    "minus": "-", "subtract": "-", "divide": "/", "slash": "/", "equals": "=", "equal": "=", "period": ".", "dot": ".",
    "decimal": ".", "comma": ",", "%": "shift+5", "percent": "shift+5", "(": "shift+9", ")": "shift+0", "!": "shift+1",
    "@": "shift+2", "#": "shift+3", "$": "shift+4", "^": "shift+6", "&": "shift+7", "_": "shift+-", "?": "shift+/",
    ":": "shift+;", '"': "shift+'", "<": "shift+,", ">": "shift+.", "{": "shift+[", "}": "shift+]", "|": "shift+\\",
    "~": "shift+`", "page_up": "pageup", "pgup": "pageup", "page_down": "pagedown", "pgdn": "pagedown",
    "arrowleft": "left", "arrowright": "right", "arrowup": "up", "arrowdown": "down", "spacebar": "space",
    "back": "backspace", "del": "delete", "forwarddelete": "delete", "ins": "insert",
}

# Linux input key codes (linux/input-event-codes.h), as on a US keyboard.
EV_CODES = {"escape": 1, "esc": 1, "backspace": 14, "tab": 15, "return": 28, "enter": 28, "space": 57, "home": 102,
            "up": 103, "pageup": 104, "left": 105, "right": 106, "end": 107, "down": 108, "pagedown": 109,
            "insert": 110, "delete": 111, "-": 12, "=": 13, "[": 26, "]": 27, ";": 39, "'": 40, "`": 41, "\\": 43,
            ",": 51, ".": 52, "/": 53, "menu": 127, "capslock": 58}
for _i, _c in enumerate("1234567890"):
    EV_CODES[_c] = 2 + _i
for _row, _start in (("qwertyuiop", 16), ("asdfghjkl", 30), ("zxcvbnm", 44)):
    for _i, _c in enumerate(_row):
        EV_CODES[_c] = _start + _i
for _n in range(1, 25):
    EV_CODES["f%d" % _n] = (58 + _n if _n <= 10 else 87 + _n - 11 if _n <= 12 else 183 + _n - 13)
EV_MODS = {MOD_CTRL: 29, MOD_SHIFT: 42, MOD_ALT: 56, MOD_SUPER: 125}

# X keysyms for the named keys (characters are their own keysym).
X_KEYSYMS = {"escape": 0xff1b, "esc": 0xff1b, "backspace": 0xff08, "tab": 0xff09, "return": 0xff0d, "enter": 0xff0d,
             "space": 0x20, "home": 0xff50, "left": 0xff51, "up": 0xff52, "right": 0xff53, "down": 0xff54,
             "pageup": 0xff55, "pagedown": 0xff56, "end": 0xff57, "insert": 0xff63, "delete": 0xffff, "menu": 0xff67,
             "capslock": 0xffe5}
for _n in range(1, 25):
    X_KEYSYMS["f%d" % _n] = 0xffbe + _n - 1
X_MODS = {MOD_CTRL: 0xffe3, MOD_SHIFT: 0xffe1, MOD_ALT: 0xffe9, MOD_SUPER: 0xffeb}

# Characters typed with Shift on a US keyboard, and the key under them.
SHIFTED = dict(zip('~!@#$%^&*()_+{}|:"<>?', '`1234567890-=[]\\;\',./'))


def parse_combo(combo):
    """"cmd+a", "shift+tab", "return", "*" → (mods, key name) or None. cmd is Ctrl, as on Windows."""
    c = combo.strip().lower()
    if c in KEY_ALIAS:
        c = KEY_ALIAS[c]
    if c == "+":
        c = "shift+="
    parts = [p.strip() for p in c.split("+")]
    if len(parts) > 1 and parts[-1] == "" and parts[-2] == "":
        parts = parts[:-2] + ["="]
        parts.insert(-1, "shift")
    mods, key = 0, None
    for i, p in enumerate(parts):
        last = i == len(parts) - 1
        m = {"cmd": MOD_CTRL, "command": MOD_CTRL, "ctrl": MOD_CTRL, "control": MOD_CTRL, "shift": MOD_SHIFT,
             "alt": MOD_ALT, "option": MOD_ALT, "opt": MOD_ALT, "super": MOD_SUPER, "win": MOD_SUPER, "meta": MOD_SUPER}.get(p)
        if m and not last:
            mods |= m
            continue
        if not last:
            return None
        p = KEY_ALIAS.get(p, p)
        if "+" in p and p != "+":
            sub = parse_combo(p)
            if not sub:
                return None
            mods |= sub[0]
            p = sub[1]
        key = p
    if key is None:
        return None
    if len(key) == 1 and key.isupper():
        key, mods = key.lower(), mods | MOD_SHIFT
    if key in SHIFTED:
        key, mods = SHIFTED[key], mods | MOD_SHIFT
    if key not in EV_CODES:
        return None
    return mods, key


def char_key(ch):
    """A character's key on a US keyboard as (mods, key name), or None (typed another way)."""
    if ch == "\n":
        return 0, "return"
    if ch == "\t":
        return 0, "tab"
    if ch == " ":
        return 0, "space"
    if "a" <= ch <= "z" or "0" <= ch <= "9" or ch in "-=[];'`\\,./":
        return 0, ch
    if "A" <= ch <= "Z":
        return MOD_SHIFT, ch.lower()
    if ch in SHIFTED:
        return MOD_SHIFT, SHIFTED[ch]
    return None


def kwin_id(uuid):
    """KWin's window UUID as a number the sidecar can carry (its first 52 bits)."""
    h = re.sub(r"[^0-9a-f]", "", uuid.lower())
    return int(h[:13] or "0", 16)


# =====================================================================================================================
# The desktop: windows (KWin, X11 or AT-SPI), real input (XTest or uinput), screenshots
# =====================================================================================================================

WAYLAND = os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))


class Win:
    __slots__ = ("id", "pid", "app", "names", "title", "r", "client", "kid", "x11", "minimized")

    def __init__(self, **kw):
        self.kid, self.x11, self.minimized, self.client = None, None, False, None
        for k, v in kw.items():
            setattr(self, k, v)
        if self.client is None:
            self.client = self.r

    def info(self):
        return {"id": self.id, "app": self.app, "title": self.title, "bounds": r_ints(self.r)}


def proc_names(pid):
    names = []
    try:
        names.append(open("/proc/%d/comm" % pid).read().strip())
    except Exception:
        pass
    try:
        names.append(os.path.basename(os.readlink("/proc/%d/exe" % pid)))
    except Exception:
        pass
    return names


def own_pids():
    """This helper, the sidecar that ran it and the Jarvis app above that: their windows are never the user's."""
    pids, p = set(), os.getpid()
    for _ in range(4):
        pids.add(p)
        try:
            p = int(open("/proc/%d/stat" % p).read().rsplit(")", 1)[1].split()[1])
        except Exception:
            break
        if p <= 1:
            break
    return pids


OWN = own_pids()


def is_jarvis(w):
    return w.pid in OWN or any((n or "").lower() in ("jarvis", "jarvis-app", "roamies") for n in w.names) or w.app.lower() == "jarvis"


_desktop_names = {}


def desktop_name(file_id):
    """The app's name as its .desktop file gives it ("Dolphin" for org.kde.dolphin)."""
    if not file_id:
        return ""
    if file_id in _desktop_names:
        return _desktop_names[file_id]
    name = ""
    dirs = [os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")] + (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    dirs += ["/var/lib/flatpak/exports/share", os.path.expanduser("~/.local/share/flatpak/exports/share")]
    fid = file_id if file_id.endswith(".desktop") else file_id + ".desktop"
    for d in dirs:
        p = os.path.join(d, "applications", fid)
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                section = ""
                for line in f:
                    line = line.strip()
                    if line.startswith("["):
                        section = line
                    elif section == "[Desktop Entry]" and line.startswith("Name="):
                        name = line[5:].strip()
                        break
            if name:
                break
        except OSError:
            continue
    _desktop_names[file_id] = name
    return name


def pretty_class(cls):
    c = (cls or "").rsplit(".", 1)[-1]
    return c[:1].upper() + c[1:] if c else ""


# ---------- D-Bus (through GLib's Gio, which python3-gi brings) ----------

_gi = None


def gio():
    global _gi
    if _gi is None:
        try:
            import gi
            from gi.repository import Gio, GLib
            _gi = (Gio, GLib)
        except Exception:
            _gi = False
    return _gi


def session_bus():
    g = gio()
    if not g:
        return None
    try:
        return g[0].bus_get_sync(g[0].BusType.SESSION, None)
    except Exception:
        return None


# ---------- KWin ----------

KWIN_COMMON = r"""
const LIST = () => (workspace.stackingOrder || workspace.clientList());
const ACTIVE = () => (workspace.activeWindow !== undefined ? workspace.activeWindow : workspace.activeClient);
const UUID = (w) => String(w.internalId);
"""

KWIN_LIST = KWIN_COMMON + r"""
const out = { windows: [], screens: [], cursor: null, active: null };
const act = ACTIVE();
for (const w of LIST()) {
  if (!(w.normalWindow || w.dialog) || w.deleted) continue;
  const g = w.frameGeometry, c = w.clientGeometry || g;
  out.windows.push({ uuid: UUID(w), pid: w.pid, cls: String(w.resourceClass || ''), name: String(w.resourceName || ''),
    title: String(w.caption || ''), desk: String(w.desktopFileName || ''), min: !!w.minimized, skip: !!w.skipTaskbar,
    b: [g.x, g.y, g.width, g.height], c: [c.x, c.y, c.width, c.height] });
}
if (act) out.active = UUID(act);
try { for (const s of (workspace.screens || [])) out.screens.push([s.geometry.x, s.geometry.y, s.geometry.width, s.geometry.height]); } catch (e) {}
try { const p = workspace.cursorPos; out.cursor = [p.x, p.y]; } catch (e) {}
callDBus("@NAME@", "/hands", "org.jarvis.Hands", "Out", JSON.stringify(out));
"""

KWIN_ACTIVATE = KWIN_COMMON + r"""
let ok = false;
for (const w of LIST()) {
  if (UUID(w) !== "@UUID@") continue;
  if (w.minimized) w.minimized = false;
  if (workspace.activeWindow !== undefined) workspace.activeWindow = w; else workspace.activeClient = w;
  ok = true;
}
callDBus("@NAME@", "/hands", "org.jarvis.Hands", "Out", JSON.stringify({ ok: ok }));
"""


def kwin_run(js, timeout=2.5):
    """Runs a KWin script that answers through callDBus; its JSON, or None (not KDE, or no answer)."""
    g = gio()
    bus = session_bus()
    if not g or not bus:
        return None
    Gio, GLib = g
    try:
        owner = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
                              GLib.Variant("(s)", ("org.kde.KWin",)), None, 0, 500, None).unpack()[0]
        if not owner:
            return None
    except Exception:
        return None
    name = "org.jarvis.hands.p%d_%d" % (os.getpid(), int(time.time() * 1000) % 100000)
    got = []
    loop = GLib.MainLoop()
    node = Gio.DBusNodeInfo.new_for_xml("<node><interface name='org.jarvis.Hands'><method name='Out'><arg type='s' direction='in'/></method></interface></node>")

    def on_call(conn, sender, path, iface, meth, params, inv):
        got.append(params.unpack()[0])
        inv.return_value(None)
        loop.quit()

    reg = bus.register_object("/hands", node.interfaces[0], on_call, None, None)
    owner_id = Gio.bus_own_name_on_connection(bus, name, 0, None, None)
    fd, path = tempfile.mkstemp(prefix="jarvis-kwin-", suffix=".js", dir=os.environ.get("XDG_RUNTIME_DIR") or None)
    with os.fdopen(fd, "w") as f:
        f.write(js.replace("@NAME@", name))
    plugin = name
    try:
        sid = bus.call_sync("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", "loadScript",
                            GLib.Variant("(ss)", (path, plugin)), None, 0, 1500, None).unpack()[0]
        started = False
        for obj in ("/Scripting/Script%d" % sid, "/%d" % sid):
            try:
                bus.call_sync("org.kde.KWin", obj, "org.kde.kwin.Script", "run", None, None, 0, 1500, None)
                started = True
                break
            except Exception:
                continue
        if not started:
            bus.call_sync("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", "start", None, None, 0, 1500, None)
        GLib.timeout_add(int(timeout * 1000), loop.quit)
        if not got:
            loop.run()
    except Exception:
        pass
    finally:
        try:
            bus.call_sync("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", "unloadScript",
                          GLib.Variant("(s)", (plugin,)), None, 0, 1000, None)
        except Exception:
            pass
        try:
            os.unlink(path)
        except OSError:
            pass
        bus.unregister_object(reg)
        Gio.bus_unown_name(owner_id)
    try:
        return json.loads(got[0]) if got else None
    except Exception:
        return None


# ---------- X11 (ctypes, no Python packages) ----------

class _X:
    def __init__(self):
        self.ok = False
        if not os.environ.get("DISPLAY"):
            return
        path = ctypes.util.find_library("X11")
        if not path:
            return
        x = ctypes.cdll.LoadLibrary(path)
        x.XOpenDisplay.restype = ctypes.c_void_p
        x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.dpy = x.XOpenDisplay(None)
        if not self.dpy:
            return
        x.XDefaultRootWindow.restype = ctypes.c_ulong
        x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x.XInternAtom.restype = ctypes.c_ulong
        x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x.XGetWindowProperty.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long, ctypes.c_int,
                                         ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
                                         ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p)]
        x.XFree.argtypes = [ctypes.c_void_p]
        x.XTranslateCoordinates.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_ulong)]
        x.XGetGeometry.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
                                   ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
                                   ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
        x.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.c_void_p]
        x.XFlush.argtypes = [ctypes.c_void_p]
        x.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XKeysymToKeycode.restype = ctypes.c_ubyte
        x.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x.XQueryPointer.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
                                    ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
                                    ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_uint)]
        x.XDisplayKeycodes.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
        x.XGetKeyboardMapping.restype = ctypes.POINTER(ctypes.c_ulong)
        x.XGetKeyboardMapping.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        x.XChangeKeyboardMapping.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_ulong), ctypes.c_int]
        x.XGetImage.restype = ctypes.c_void_p
        x.XGetImage.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int]
        self.x = x
        self.root = x.XDefaultRootWindow(self.dpy)
        self.tst = None
        tpath = ctypes.util.find_library("Xtst")
        if tpath:
            t = ctypes.cdll.LoadLibrary(tpath)
            t.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
            t.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
            t.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
            self.tst = t
        self.ok = True

    def atom(self, name):
        return self.x.XInternAtom(self.dpy, name.encode(), 0)

    def prop(self, win, name, kind="card"):
        t, fmt, n, after, data = ctypes.c_ulong(), ctypes.c_int(), ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p()
        if self.x.XGetWindowProperty(self.dpy, win, self.atom(name), 0, 1 << 16, 0, 0, ctypes.byref(t), ctypes.byref(fmt),
                                     ctypes.byref(n), ctypes.byref(after), ctypes.byref(data)) != 0 or not data.value:
            return None
        try:
            if kind == "card":
                if fmt.value != 32:
                    return []
                arr = ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))
                return [arr[i] for i in range(n.value)]
            raw = ctypes.string_at(data, n.value)
            return raw.decode("utf-8", "replace")
        finally:
            self.x.XFree(data)

    def geometry(self, win):
        root, gx, gy = ctypes.c_ulong(), ctypes.c_int(), ctypes.c_int()
        w, h, bw, d = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
        if not self.x.XGetGeometry(self.dpy, win, ctypes.byref(root), ctypes.byref(gx), ctypes.byref(gy), ctypes.byref(w),
                                   ctypes.byref(h), ctypes.byref(bw), ctypes.byref(d)):
            return None
        ox, oy, child = ctypes.c_int(), ctypes.c_int(), ctypes.c_ulong()
        self.x.XTranslateCoordinates(self.dpy, win, self.root, 0, 0, ctypes.byref(ox), ctypes.byref(oy), ctypes.byref(child))
        return [ox.value, oy.value, w.value, h.value]

    def windows(self):
        ids = self.prop(self.root, "_NET_CLIENT_LIST_STACKING") or self.prop(self.root, "_NET_CLIENT_LIST") or []
        act = (self.prop(self.root, "_NET_ACTIVE_WINDOW") or [0])[0]
        skip_types = {self.atom(n) for n in ("_NET_WM_WINDOW_TYPE_DOCK", "_NET_WM_WINDOW_TYPE_DESKTOP", "_NET_WM_WINDOW_TYPE_TOOLBAR",
                                             "_NET_WM_WINDOW_TYPE_MENU", "_NET_WM_WINDOW_TYPE_SPLASH", "_NET_WM_WINDOW_TYPE_NOTIFICATION")}
        hidden = self.atom("_NET_WM_STATE_HIDDEN")
        res = []
        for wid in reversed(ids):
            if set(self.prop(wid, "_NET_WM_WINDOW_TYPE") or []) & skip_types:
                continue
            g = self.geometry(wid)
            if not g:
                continue
            ext = self.prop(wid, "_NET_FRAME_EXTENTS") or [0, 0, 0, 0]
            frame = [g[0] - ext[0], g[1] - ext[2], g[2] + ext[0] + ext[1], g[3] + ext[2] + ext[3]] if len(ext) == 4 else g
            pid = (self.prop(wid, "_NET_WM_PID") or [0])[0]
            cls = (self.prop(wid, "WM_CLASS", "str") or "").split("\0")
            title = self.prop(wid, "_NET_WM_NAME", "str") or self.prop(wid, "WM_NAME", "str") or ""
            names = [c for c in cls if c] + proc_names(pid)
            res.append({"xid": wid, "pid": pid, "cls": cls[-2] if len(cls) >= 2 else (cls[0] if cls else ""), "names": names,
                        "title": title, "b": frame, "c": g, "min": hidden in (self.prop(wid, "_NET_WM_STATE") or []), "active": wid == act})
        return res

    def activate(self, wid):
        class XClientMessageEvent(ctypes.Structure):
            _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int), ("display", ctypes.c_void_p),
                        ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong), ("format", ctypes.c_int), ("data", ctypes.c_long * 5)]

        class XEvent(ctypes.Union):
            _fields_ = [("xclient", XClientMessageEvent), ("pad", ctypes.c_long * 24)]
        ev = XEvent()
        ev.xclient.type = 33  # ClientMessage
        ev.xclient.send_event = 1
        ev.xclient.window = wid
        ev.xclient.message_type = self.atom("_NET_ACTIVE_WINDOW")
        ev.xclient.format = 32
        ev.xclient.data[0] = 2  # from a pager: not focus stealing
        ev.xclient.data[1] = 0
        self.x.XSendEvent(self.dpy, self.root, 0, (1 << 20) | (1 << 19), ctypes.byref(ev))
        self.x.XFlush(self.dpy)

    def pointer(self):
        r, c = ctypes.c_ulong(), ctypes.c_ulong()
        rx, ry, wx, wy, m = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_uint()
        self.x.XQueryPointer(self.dpy, self.root, ctypes.byref(r), ctypes.byref(c), ctypes.byref(rx), ctypes.byref(ry),
                             ctypes.byref(wx), ctypes.byref(wy), ctypes.byref(m))
        return rx.value, ry.value

    def root_size(self):
        g = self.geometry(self.root)
        return g[2:] if g else [1920, 1080]

    def screenshot_png(self, path):
        w, h = self.root_size()
        img = self.x.XGetImage(self.dpy, self.root, 0, 0, w, h, 0xFFFFFFFF, 2)  # ZPixmap
        if not img:
            return False

        class XImage(ctypes.Structure):
            _fields_ = [("width", ctypes.c_int), ("height", ctypes.c_int), ("xoffset", ctypes.c_int), ("format", ctypes.c_int),
                        ("data", ctypes.c_void_p), ("byte_order", ctypes.c_int), ("bitmap_unit", ctypes.c_int),
                        ("bitmap_bit_order", ctypes.c_int), ("bitmap_pad", ctypes.c_int), ("depth", ctypes.c_int),
                        ("bytes_per_line", ctypes.c_int), ("bits_per_pixel", ctypes.c_int)]
        im = ctypes.cast(img, ctypes.POINTER(XImage)).contents
        if im.bits_per_pixel != 32:
            return False
        raw = ctypes.string_at(im.data, im.bytes_per_line * h)
        write_png(path, w, h, raw, im.bytes_per_line)
        return True


_x = None


def xdisplay():
    global _x
    if _x is None:
        try:
            _x = _X()
        except Exception:
            _x = False
    return _x if _x and _x.ok else None


def write_png(path, w, h, bgrx, stride):
    """BGRX rows (the X server's 32-bit pixels) as an RGB PNG, with nothing but zlib."""
    import zlib
    rows = bytearray()
    for y in range(h):
        row = bgrx[y * stride:y * stride + w * 4]
        rgb = bytearray(w * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = row[2::4], row[1::4], row[0::4]
        rows += b"\0" + rgb

    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(bytes(rows), 6)) + chunk(b"IEND", b""))


# ---------- the window list, whichever way this desktop gives it ----------

_state = {"kwin": None, "screens": None, "cursor": None}


def windows():
    """App windows, front to back, never Jarvis' own."""
    res = []
    _state["active"] = None
    k = kwin_run(KWIN_LIST)
    if k is not None:
        _state["kwin"] = True
        _state["screens"] = k.get("screens") or None
        _state["cursor"] = k.get("cursor")
        for w in reversed(k.get("windows", [])):
            if w.get("skip") and not w.get("title"):
                continue
            names = proc_names(w.get("pid") or 0) + [w.get("name", ""), w.get("cls", ""), w.get("desk", "")]
            app = desktop_name(w.get("desk")) or pretty_class(w.get("cls")) or (names[-1] if names else "")
            win = Win(id=kwin_id(w["uuid"]), pid=w.get("pid") or 0, app=app, names=[n for n in names if n], title=w.get("title", ""),
                      r=[float(v) for v in w["b"]], client=[float(v) for v in w["c"]], kid=w["uuid"], minimized=w.get("min", False))
            win.x11 = w["uuid"] == k.get("active")  # reused below as "is active"
            if not is_jarvis(win):
                res.append(win)
        # Active first (KWin's stacking order can keep a just-activated window below for a moment).
        res.sort(key=lambda w: 0 if w.x11 else 1)
        for w in res:
            w.x11 = None
        if any(w.kid == k.get("active") for w in res):
            _state["active"] = next(w.id for w in res if w.kid == k.get("active"))
        return res
    _state["kwin"] = False
    x = xdisplay() if not WAYLAND else None
    if x:
        for w in x.windows():
            app = desktop_name(w["cls"]) or pretty_class(w["cls"]) or (w["names"][0] if w["names"] else "")
            win = Win(id=int(w["xid"]), pid=w["pid"], app=app, names=w["names"], title=w["title"], r=[float(v) for v in w["b"]],
                      client=[float(v) for v in w["c"]], minimized=w["min"])
            win.x11 = int(w["xid"])
            if w["active"]:
                _state["active"] = win.id
            if not is_jarvis(win):
                res.append(win)
        return res
    # No window manager to ask (GNOME on Wayland): the apps' own accessible frames, without positions.
    for f in atspi_frames():
        win = Win(id=f["id"], pid=f["pid"], app=f["app"], names=proc_names(f["pid"]) + [f["app"]], title=f["title"], r=f["r"])
        if f.get("active"):
            _state["active"] = win.id
        if not is_jarvis(win):
            res.append(win)
    res.sort(key=lambda w: 0 if w.id == _state.get("active") else 1)
    return res


def positions_known():
    return _state.get("kwin") or (not WAYLAND and xdisplay() is not None)


def main_window(wins):
    if not wins:
        return None
    big = max(r_area(w.r) for w in wins)
    for w in wins:
        if not w.minimized and (w.title or r_area(w.r) >= big * 0.05):
            return w
    return wins[0]


def resolve(target, wins=None):
    wins = windows() if wins is None else wins
    if target == "front":
        act = _state.get("active")
        for w in wins:
            if w.id == act:
                return w
        return next((w for w in wins if not w.minimized), None)
    if target.startswith("window:"):
        try:
            wid = int(target[7:])
        except ValueError:
            return None
        return next((w for w in wins if w.id == wid), None)
    if target.startswith("app:"):
        name = target[4:]
        return main_window([w for w in wins if app_matches(w.app, w.names, name)])
    return None


def no_window(target):
    return "No matching window is open%s." % ((" for " + target[4:]) if target.startswith("app:") else "")


def window_at(wins, x, y):
    for w in wins:
        if not w.minimized and r_contains(w.r, x, y):
            return w
    return None


def activate(w):
    if w.kid:
        r = kwin_run(KWIN_ACTIVATE.replace("@UUID@", w.kid))
        return bool(r and r.get("ok"))
    x = xdisplay()
    if x and w.x11:
        x.activate(w.x11)
        return True
    return False


def desktop_rect():
    s = _state.get("screens")
    if s:
        r = [float(v) for v in s[0]]
        for o in s[1:]:
            r = r_union(r, [float(v) for v in o])
        return r
    x = xdisplay() if not WAYLAND else None
    if x:
        w, h = x.root_size()
        return [0.0, 0.0, float(w), float(h)]
    return [0.0, 0.0, 1920.0, 1080.0]


# ---------- real input ----------

class Uinput:
    """A virtual absolute mouse (like a VM's tablet) and keyboard. Wayland compositors take them as real devices."""
    EV_SYN, EV_KEY, EV_REL, EV_ABS = 0, 1, 2, 3

    def __init__(self, desk):
        self.desk = desk
        self.mouse = self._make(b"Jarvis hands pointer", mouse=True)
        self.kbd = self._make(b"Jarvis hands keyboard", mouse=False)
        ms(450)  # the compositor picks new devices up after a moment

    def _make(self, name, mouse):
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        io = lambda req, v: fcntl.ioctl(fd, req, v)
        io(0x40045564, self.EV_KEY)
        io(0x40045564, self.EV_SYN)
        if mouse:
            io(0x40045564, self.EV_ABS)
            io(0x40045564, self.EV_REL)
            for b in (0x110, 0x111, 0x112):
                io(0x40045565, b)
            for rel in (6, 8):  # REL_HWHEEL, REL_WHEEL
                io(0x40045566, rel)
            for code in (0, 1):
                fcntl.ioctl(fd, 0x401c5504, struct.pack("HHiiiiii", code, 0, 0, 0, 65535, 0, 0, 0))
        else:
            for k in range(1, 249):
                io(0x40045565, k)
        fcntl.ioctl(fd, 0x405c5503, struct.pack("HHHH80sI", 3, 0x4a52, 0x4844 if mouse else 0x4b42, 1, name, 0))
        fcntl.ioctl(fd, 0x5501)
        return fd

    def _ev(self, fd, t, c, v):
        os.write(fd, struct.pack("llHHi", 0, 0, t, c, v))

    def _syn(self, fd):
        self._ev(fd, self.EV_SYN, 0, 0)

    def move(self, x, y):
        d = self.desk
        ax = int(round((min(max(x, d[0]), d[0] + d[2] - 1) - d[0]) * 65535 / max(1, d[2] - 1)))
        ay = int(round((min(max(y, d[1]), d[1] + d[3] - 1) - d[1]) * 65535 / max(1, d[3] - 1)))
        self._ev(self.mouse, self.EV_ABS, 0, ax)
        self._ev(self.mouse, self.EV_ABS, 1, ay)
        self._syn(self.mouse)

    def button(self, b, down):
        self._ev(self.mouse, self.EV_KEY, {1: 0x110, 2: 0x112, 3: 0x111}[b], 1 if down else 0)
        self._syn(self.mouse)

    def wheel(self, dy, dx):
        if dy:
            self._ev(self.mouse, self.EV_REL, 8, dy)
        if dx:
            self._ev(self.mouse, self.EV_REL, 6, dx)
        self._syn(self.mouse)

    def key(self, code, down):
        self._ev(self.kbd, self.EV_KEY, code, 1 if down else 0)
        self._syn(self.kbd)

    def combo(self, mods, key):
        mk = [EV_MODS[m] for m in (MOD_CTRL, MOD_SHIFT, MOD_ALT, MOD_SUPER) if mods & m]
        for m in mk:
            self.key(m, True)
        self.key(EV_CODES[key], True)
        ms(12)
        self.key(EV_CODES[key], False)
        for m in reversed(mk):
            self.key(m, False)
        ms(12)

    def type_char(self, ch):
        k = char_key(ch)
        if not k:
            return False
        self.combo(*k)
        return True

    def close(self):
        for fd in (self.mouse, self.kbd):
            try:
                fcntl.ioctl(fd, 0x5502)
                os.close(fd)
            except OSError:
                pass


class XTest:
    def __init__(self, x):
        self.x = x
        self.spare = None

    def move(self, px, py):
        self.x.tst.XTestFakeMotionEvent(self.x.dpy, -1, int(px), int(py), 0)
        self.x.x.XFlush(self.x.dpy)

    def button(self, b, down):
        self.x.tst.XTestFakeButtonEvent(self.x.dpy, b, 1 if down else 0, 0)
        self.x.x.XFlush(self.x.dpy)

    def wheel(self, dy, dx):
        for b, n in ((4 if dy > 0 else 5, abs(dy)), (7 if dx > 0 else 6, abs(dx))):
            for _ in range(n):
                self.button(b, True)
                self.button(b, False)

    def _code(self, keysym):
        code = self.x.x.XKeysymToKeycode(self.x.dpy, keysym)
        if code:
            return code
        # Not on the keyboard (é, emoji): borrow an unused key code for it, as xdotool does.
        lo, hi = ctypes.c_int(), ctypes.c_int()
        self.x.x.XDisplayKeycodes(self.x.dpy, ctypes.byref(lo), ctypes.byref(hi))
        if self.spare is None:
            per = ctypes.c_int()
            m = self.x.x.XGetKeyboardMapping(self.x.dpy, lo.value, hi.value - lo.value + 1, ctypes.byref(per))
            for i in range(hi.value - lo.value, -1, -1):
                if all(m[i * per.value + j] == 0 for j in range(per.value)):
                    self.spare = lo.value + i
                    break
            self.x.x.XFree(m)
        if self.spare is None:
            return 0
        syms = (ctypes.c_ulong * 2)(keysym, keysym)
        self.x.x.XChangeKeyboardMapping(self.x.dpy, self.spare, 2, syms, 1)
        self.x.x.XSync(self.x.dpy, 0)
        ms(20)
        return self.spare

    def key_sym(self, keysym, down):
        code = self._code(keysym)
        if code:
            self.x.tst.XTestFakeKeyEvent(self.x.dpy, code, 1 if down else 0, 0)
            self.x.x.XFlush(self.x.dpy)
        return bool(code)

    def combo(self, mods, key):
        mk = [X_MODS[m] for m in (MOD_CTRL, MOD_SHIFT, MOD_ALT, MOD_SUPER) if mods & m]
        sym = X_KEYSYMS.get(key, ord(key) if len(key) == 1 else 0)
        for m in mk:
            self.key_sym(m, True)
        self.key_sym(sym, True)
        self.key_sym(sym, False)
        for m in reversed(mk):
            self.key_sym(m, False)
        ms(12)

    def type_char(self, ch):
        if ch in "\n\t":
            self.combo(0, "return" if ch == "\n" else "tab")
            return True
        o = ord(ch)
        sym = o if (0x20 <= o <= 0x7e or 0xa0 <= o <= 0xff) else 0x01000000 + o
        ok = self.key_sym(sym, True) and self.key_sym(sym, False)
        ms(8)
        return ok

    def close(self):
        if self.spare is not None:
            syms = (ctypes.c_ulong * 2)(0, 0)
            self.x.x.XChangeKeyboardMapping(self.x.dpy, self.spare, 2, syms, 1)
            self.x.x.XFlush(self.x.dpy)


_input = None
UINPUT_HELP = ("Jarvis can't use a virtual mouse and keyboard on this desktop: /dev/uinput isn't open to this user. "
               "Tell the user to run: sudo usermod -aG input $USER (then log out and back in), or add a udev rule giving the "
               "input group access to /dev/uinput. Until then, use controls by id or click_text, which work without it.")


def real_input():
    """The real mouse and keyboard: XTest on X11, uinput on Wayland. Raises with what's missing."""
    global _input
    if _input:
        return _input
    if not WAYLAND:
        x = xdisplay()
        if x and x.tst:
            _input = XTest(x)
            return _input
    if not os.access("/dev/uinput", os.W_OK):
        raise RuntimeError(UINPUT_HELP)
    try:
        _input = Uinput(desktop_rect())
    except OSError as e:
        raise RuntimeError(UINPUT_HELP + " (%s)" % e)
    return _input


def click(x, y, button=1, double=False):
    inp = real_input()
    inp.move(x, y)
    ms(60)
    for _ in range(2 if double else 1):
        inp.button(button, True)
        ms(40)
        inp.button(button, False)
        ms(60)


def wheel(x, y, dy, dx=0):
    inp = real_input()
    inp.move(x, y)
    ms(30)
    inp.wheel(dy, dx)


def press_key(combo):
    k = parse_combo(combo)
    if not k:
        return False
    real_input().combo(*k)
    return True


def type_text(s, field=None):
    """Types characters with keys. Ones no key types (non-US characters on Wayland's virtual keyboard) go straight
    into the field at its cursor, when one is given. Returns what couldn't be typed at all."""
    inp = real_input()
    missed = ""
    for ch in s:
        if ch == "\r":
            continue
        if inp.type_char(ch):
            continue
        if field is not None:
            ms(40)  # the keys before it land first
            if insert_at_caret(field, ch):
                continue
        missed += ch
    return missed


# ---------- screenshots and OCR ----------

def screenshot(path):
    x = xdisplay() if not WAYLAND else None
    if x and x.screenshot_png(path):
        return True
    for cmd in (["spectacle", "-b", "-n", "-f", "-o", path], ["grim", path], ["gnome-screenshot", "-f", path]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            except Exception:
                continue
            if os.path.exists(path) and os.path.getsize(path) > 0:
                return True
    return False


def png_size(path):
    with open(path, "rb") as f:
        head = f.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", head[16:24])


def ocr_find(area, q, all_):
    if not shutil.which("tesseract"):
        raise RuntimeError("Reading the screen needs tesseract (the tesseract or tesseract-ocr package).")
    fd, path = tempfile.mkstemp(prefix="jarvis-ocr-", suffix=".png")
    os.close(fd)
    try:
        os.unlink(path)
        if not screenshot(path):
            raise RuntimeError("Couldn't take a screenshot to read (no X screen, spectacle, grim or gnome-screenshot).")
        size = png_size(path)
        desk = desktop_rect()
        sx = desk[2] / size[0] if size else 1.0
        sy = desk[3] / size[1] if size else 1.0
        r = subprocess.run(["tesseract", path, "stdout", "--psm", "11", "tsv"], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError("Reading the screen failed: " + r.stderr.strip()[:200])
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    lines = {}
    for row in r.stdout.splitlines()[1:]:
        c = row.split("\t")
        if len(c) < 12 or c[0] != "5" or not c[11].strip():
            continue
        key = (c[2], c[3], c[4])
        box = [desk[0] + int(c[6]) * sx, desk[1] + int(c[7]) * sy, int(c[8]) * sx, int(c[9]) * sy]
        lines.setdefault(key, []).append((c[11].strip(), box))
    found = []
    for words in lines.values():
        text = " ".join(w for w, _ in words)
        for m in ocr_matches(words, q):
            if area is None or r_contains(area, *r_mid(m)):
                found.append((m, text))
    found.sort(key=lambda f: (round(f[0][1] / 5), f[0][0]))
    if not all_:
        found = found[:1]
    return [{"text": t, "role": "text", "bounds": r_tenths(b)} for b, t in found]


# =====================================================================================================================
# AT-SPI: the apps' controls
# =====================================================================================================================

_atspi = None


def atspi():
    global _atspi
    if _atspi is None:
        try:
            import gi
            gi.require_version("Atspi", "2.0")
            from gi.repository import Atspi
            ensure_a11y()
            try:
                Atspi.set_timeout(1500, 4000)
            except Exception:
                pass
            _atspi = Atspi
        except Exception:
            _atspi = False
    return _atspi or None


def ensure_a11y():
    """Switches the accessibility bus on for this session when it's off: Qt and GTK apps then share their controls
    (Qt right away; some apps, like Chrome and Electron ones, only once they're restarted)."""
    g, bus = gio(), session_bus()
    if not g or not bus:
        return
    Gio, GLib = g
    try:
        cur = bus.call_sync("org.a11y.Bus", "/org/a11y/bus", "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("org.a11y.Status", "IsEnabled")), None, 0, 800, None).unpack()[0]
        if not cur:
            bus.call_sync("org.a11y.Bus", "/org/a11y/bus", "org.freedesktop.DBus.Properties", "Set",
                          GLib.Variant("(ssv)", ("org.a11y.Status", "IsEnabled", GLib.Variant("b", True))), None, 0, 800, None)
            ms(700)
    except Exception:
        pass


def _st(acc, name):
    A = atspi()
    try:
        return acc.get_state_set().contains(getattr(A.StateType, name))
    except Exception:
        return False


def atspi_frames():
    """Every app's top-level frames (for desktops that don't list windows): id, pid, app, title, rect."""
    A = atspi()
    if not A:
        return []
    res = []
    try:
        desk = A.get_desktop(0)
        for i in range(desk.get_child_count()):
            app = desk.get_child_at_index(i)
            if not app:
                continue
            try:
                pid, aname = app.get_process_id(), app.get_name()
                for j in range(min(app.get_child_count(), 20)):
                    f = app.get_child_at_index(j)
                    if not f or f.get_role_name() not in ("frame", "window", "dialog", "alert", "file chooser"):
                        continue
                    if not _st(f, "SHOWING"):
                        continue
                    e = f.get_extents(A.CoordType.SCREEN)
                    res.append({"id": (pid << 8) + j, "pid": pid, "app": aname, "title": f.get_name() or "", "r": [float(e.x), float(e.y), float(e.width), float(e.height)],
                                "active": _st(f, "ACTIVE")})
            except Exception:
                continue
    except Exception:
        pass
    return res


FIELD_ROLES = {"entry", "text", "password text", "spin button", "combo box", "document web", "document text", "terminal", "editbar", "search box"}
CONTROL_PRESS_NAMES = ("click", "press", "activate", "jump", "open", "invoke", "toggle", "switch", "check", "uncheck", "cycle",
                       "select", "expand or contract", "expand", "showmenu", "show menu")


class Node:
    __slots__ = ("acc", "role", "name", "desc", "r", "parent", "kids", "visible", "enabled", "focused", "editable", "password",
                 "multi", "checked", "web", "_value")

    def value(self):
        if self._value is None:
            self._value = read_value(self)
        return self._value

    def is_field(self):
        if self.role in ("entry", "password text", "spin button", "search box"):
            return True
        if self.role in ("text", "document web", "document text", "paragraph", "section") and self.editable:
            return True
        return self.role == "combo box" and self.editable

    def word(self):
        """The control's role, worded like the macOS helper; None: not a control."""
        r = self.role
        if r in ("push button", "button", "toggle button"):
            return "button"
        if r in ("check box", "check menu item", "switch"):
            return "checkbox"
        if r in ("radio button", "radio menu item"):
            return "radio"
        if r == "combo box":
            return "combo box" if self.editable else "dropdown"
        if r == "password text" or (self.password and self.is_field()):
            return "password field"
        if self.is_field():
            return "text area" if self.multi or r.startswith("document") else "text field"
        return {"link": "link", "slider": "slider", "page tab": "tab", "menu item": "menu item", "menu": "menu button",
                "list item": "list item", "tree item": "tree item", "table cell": "item", "push button menu": "menu button",
                "spin button": "stepper"}.get(r)

    def kind(self):
        return self.word() or {"label": "statictext", "static": "statictext", "text": "statictext", "heading": "heading",
                               "paragraph": "statictext", "image": "image", "icon": "image", "panel": "group", "section": "group",
                               "list": "list", "menu": "menu", "document web": "webarea", "frame": "window",
                               "table": "table", "tree table": "table"}.get(self.role, "element")


def read_value(n):
    if n.password:
        return ""
    a = n.acc
    try:
        if n.role in ("check box", "check menu item", "switch", "radio button", "radio menu item", "toggle button"):
            return ""
        if n.is_field() or n.role in ("text", "label", "static", "paragraph", "heading"):
            t = text_now(a)
            if t is not None:
                return t
        if n.role in ("slider", "spin button", "progress bar", "scroll bar"):
            if a.get_value_iface() is not None:
                x = atspi().Value.get_current_value(a)
                return ("%d" % x) if float(x).is_integer() else ("%.2f" % x)
        if n.role == "combo box" and not n.editable:
            return n.name
    except Exception:
        pass
    return ""


class Tree:
    """An app window's accessible tree, read once: nodes in document order with their global rects."""

    def __init__(self, root, offset=(0.0, 0.0), cap=3500, web=False):
        self.nodes = []
        self.offset = offset
        if root is not None:
            self._read(root, None, 0, cap, web)

    def _read(self, acc, parent, depth, cap, web):
        A = atspi()
        stack = [(acc, parent, depth, web)]
        while stack and len(self.nodes) < cap:
            a, p, d, inweb = stack.pop()
            try:
                role = a.get_role_name()
                ss = a.get_state_set()
                has = lambda s: ss.contains(getattr(A.StateType, s))
                visible = has("VISIBLE") or p is None
                if not visible and role not in ("document web",):
                    continue
                n = Node()
                n.acc, n.role, n.parent, n.kids = a, role, p, []
                n.name = (a.get_name() or "").strip()
                try:
                    n.desc = (a.get_description() or "").strip()
                except Exception:
                    n.desc = ""
                n.visible = has("SHOWING")
                n.enabled = has("ENABLED") or has("SENSITIVE")
                n.focused = has("FOCUSED")
                n.editable = has("EDITABLE")
                n.password = role == "password text" or (has("EDITABLE") and "password" in n.name.lower() and role == "entry")
                n.multi = has("MULTI_LINE")
                n.checked = has("CHECKED") or has("PRESSED")
                n.web = inweb or role == "document web"
                n._value = None
                n.r = None
                try:
                    e = a.get_extents(A.CoordType.SCREEN)
                    if e.width > 0 and e.height > 0:
                        n.r = [e.x + self.offset[0], e.y + self.offset[1], float(e.width), float(e.height)]
                except Exception:
                    pass
                k = len(self.nodes)
                self.nodes.append(n)
                if p is not None:
                    self.nodes[p].kids.append(k)
                cnt = a.get_child_count()
                # Huge lists (a folder of thousands, a spreadsheet): the first rows only.
                kids = [a.get_child_at_index(i) for i in range(min(cnt, 400))]
                for c in reversed(kids):
                    if c is not None:
                        stack.append((c, k, d + 1, n.web))
            except Exception:
                continue

    def index_of(self, acc):
        for i, n in enumerate(self.nodes):
            if n.acc == acc:
                return i
        return None

    def label(self, i):
        n = self.nodes[i]
        if n.name:
            return n.name
        if n.desc:
            return n.desc
        # A button or row named by the text inside it.
        parts = []
        for k in n.kids[:6]:
            c = self.nodes[k]
            if c.role in ("label", "static", "text", "image", "icon") and c.name:
                parts.append(c.name)
            elif not c.kids and c.name:
                parts.append(c.name)
        if parts:
            return " ".join(parts)
        if n.role in ("list item", "table cell", "tree item", "page tab"):
            for k in n.kids[:8]:
                for kk in [k] + self.nodes[k].kids[:4]:
                    t = self.nodes[kk].value() if self.nodes[kk].role in ("text", "label", "static") else ""
                    if t.strip():
                        return t.strip()
        return ""

    def nearby_label(self, i):
        """A field without a name: the label just before it (a sibling's text, or its parent's)."""
        cur = i
        for _ in range(3):
            p = self.nodes[cur].parent
            if p is None:
                return None
            kids = self.nodes[p].kids
            if cur in kids:
                for sib in reversed(kids[:kids.index(cur)]):
                    n = self.nodes[sib]
                    if n.is_field() or n.word():
                        break
                    t = n.name or (n.value() if n.role in ("label", "static", "text") else "")
                    if len(t.strip()) >= 2:
                        return t.strip()[:60]
            cur = p
        return None

    def walk(self, view, limit=260):
        """Every control, numbered. Ones scrolled out of view come after the visible ones (marked offscreen)."""
        found, hidden = [], []
        for i, n in enumerate(self.nodes):
            if len(found) >= limit:
                break
            role = n.word()
            if not role or not n.r or n.r[2] <= 1 or n.r[3] <= 1 or not n.enabled:
                continue
            # Table cells and menus count as controls only when they can be acted on.
            if n.role in ("table cell", "menu") and not (n.name or n.kids):
                continue
            label = self.label(i)
            if not label.strip() and n.is_field():
                label = self.nearby_label(i) or ""
            if n.role in ("table cell", "list item", "tree item") and not label.strip():
                continue
            item = {"role": role, "label": label[:80], "bounds": r_ints(n.r)}
            if role in ("checkbox", "radio"):
                item["value"] = "on" if n.checked else "off"
            else:
                v = n.value()
                if v and not n.password and v != label:
                    item["value"] = v[:80]
            if n.focused:
                item["focused"] = True
            inter = r_inter(view, n.r)
            if n.visible and inter and r_area(inter) >= r_area(n.r) * 0.5:
                found.append((n, item))
            elif len(hidden) < 40:
                item["offscreen"] = True
                hidden.append((n, item))
        room = max(0, limit - len(found))
        res = found + hidden[:room]
        for k, (_, item) in enumerate(res):
            item["id"] = k + 1
        return res

    def texts(self, n):
        """The texts a node may match by: its value, name and description."""
        ts = []
        if n.role in ("text", "label", "static", "paragraph", "heading", "link", "list item", "table cell", "entry") or n.is_field():
            v = n.value()
            if v:
                ts.append(v)
        for t in (n.name, n.desc):
            if t:
                ts.append(t)
        return ts

    def find_text(self, win, query, hidden, limit):
        q = text_fold(query.strip())
        if not q:
            return []
        hits = []
        for i, n in enumerate(self.nodes):
            if not n.r or n.r[2] <= 1 or n.r[3] <= 1:
                continue
            t = next((t for t in self.texts(n) if q in text_fold(t)), None)
            if t is None:
                continue
            if not hidden and (not n.visible or not r_inter(win, n.r)):
                continue
            score = match_score(text_fold(t.strip()), q)
            hits.append((score, 0 if n.web else 1, r_area(n.r), i,
                         {"text": t[:80], "match": MATCH_NAMES[score], "role": n.kind(), "bounds": r_ints(n.r)}))
        hits.sort(key=lambda h: (h[0], h[1], h[2]))
        return [(self.nodes[h[3]], h[4], h[3]) for h in hits[:limit]]

    def scan_text(self, win):
        on, off, seen_on, seen_off = [], [], set(), set()
        for n in self.nodes:
            if n.role not in ("label", "static", "text", "paragraph", "heading", "link", "list item", "table cell", "caption", "page tab"):
                continue
            if n.is_field():
                continue
            t = (n.name or n.value()).strip()
            if not t or not n.r or len(t) > 2000:
                continue
            if n.visible and r_inter(win, n.r):
                if t not in seen_on:
                    seen_on.add(t)
                    on.append((n.r[1], n.r[0], t[:400]))
            elif t not in seen_off:
                seen_off.add(t)
                off.append((n.r[1], t[:400]))
        return on, off


def find_frame(w):
    """The accessible frame for a window: same process, then same title; also its offset to screen points."""
    A = atspi()
    if not A:
        return None, (0.0, 0.0)
    cands = []
    try:
        desk = A.get_desktop(0)
        for i in range(desk.get_child_count()):
            app = desk.get_child_at_index(i)
            if not app:
                continue
            try:
                if app.get_process_id() != w.pid:
                    continue
                for j in range(min(app.get_child_count(), 40)):
                    f = app.get_child_at_index(j)
                    if f is not None:
                        cands.append(f)
            except Exception:
                continue
    except Exception:
        return None, (0.0, 0.0)
    if not cands:
        return None, (0.0, 0.0)
    title = (w.title or "").strip()

    def score(f):
        try:
            name = (f.get_name() or "").strip()
        except Exception:
            name = ""
        s = 0
        if title and name == title:
            s += 8
        elif title and name and (name in title or title in name):
            s += 4
        if _st(f, "ACTIVE"):
            s += 2
        if _st(f, "SHOWING"):
            s += 1
        return s
    best = max(cands, key=score)
    off = (0.0, 0.0)
    if positions_known():
        # Native Wayland apps give positions inside their window (they can't know where it is); X11 apps give real
        # screen positions. A frame reported at 0,0 when its window isn't there is the first kind.
        try:
            e = best.get_extents(A.CoordType.SCREEN)
            c = w.client
            if WAYLAND and abs(e.x) < 2 and abs(e.y) < 2 and (abs(c[0]) >= 2 or abs(c[1]) >= 2):
                off = (c[0], c[1])
        except Exception:
            pass
    return best, off


_trees = {}


def tree_of(w, fresh=False):
    if not fresh and w.id in _trees:
        return _trees[w.id]
    f, off = find_frame(w)
    t = Tree(f, off, web=False) if f is not None else Tree(None)
    _trees[w.id] = t
    return t


def view_of(w, t):
    """The part of the screen the window shows, in the tree's coordinates."""
    if positions_known():
        return w.client
    root = t.nodes[0].r if t.nodes else None
    return root or w.r


def walk(w):
    t = tree_of(w, fresh=True)
    return t.walk(view_of(w, t), 260)


def no_controls_note(w):
    if not atspi():
        return ("Reading app controls needs python3-gi with AT-SPI (python3-gi and gir1.2-atspi-2.0, or python-gobject and "
                "at-spi2-core). Use a screenshot plus click_at, or click_text, which reads the screen.")
    if is_browser(w.names) or any(n.lower() in ("electron", "code", "code-oss", "slack", "discord", "spotify", "obsidian") for n in w.names):
        return ("This app shares no controls yet: Chrome, Electron and similar apps only share them when started after "
                "accessibility is on (it is now), so they show up once the app is restarted. Meanwhile use a screenshot plus "
                "click_at, or click_text, which reads the screen.")
    return "This app shares no controls. Use a screenshot plus click at coordinates instead."


# ---------- doing things through AT-SPI (no cursor needed) ----------

ITEM_ROLES = ("list item", "tree item", "table cell", "icon", "table row")
REAL_ACTIONS = ("click", "press", "activate", "jump", "open", "invoke")


def press(acc, role=None):
    """Runs an element's press-like action (press, click, activate…). True if it had one. Focus and context-menu
    actions (Qt gives most widgets "SetFocus") don't count. A row in a list or tree whose only action selects it (Qt's
    "Toggle") isn't pressed either: a click opens it, as the user would, when positions are known."""
    try:
        A = atspi()
        if acc.get_action_iface() is None:
            return False
        best = None
        for i in range(A.Action.get_n_actions(acc)):
            try:
                nm = (A.Action.get_action_name(acc, i) or "").lower().replace("_", " ").replace("-", " ")
            except Exception:
                continue
            rank = next((k for k, p in enumerate(CONTROL_PRESS_NAMES) if nm == p), None)
            if rank is not None and (best is None or rank < best[0]):
                best = (rank, i, nm)
        if best is None:
            return False
        if role in ITEM_ROLES and positions_known() and best[2] not in REAL_ACTIONS:
            return False
        return bool(A.Action.do_action(acc, best[1]))
    except Exception:
        return False


def focus(acc):
    try:
        return acc.get_component_iface() is not None and bool(atspi().Component.grab_focus(acc))
    except Exception:
        return False


def scroll_into_view(acc):
    A = atspi()
    try:
        return acc.get_component_iface() is not None and bool(A.Component.scroll_to(acc, A.ScrollType.ANYWHERE))
    except Exception:
        return False


def set_text(acc, text):
    try:
        return acc.get_editable_text_iface() is not None and bool(atspi().EditableText.set_text_contents(acc, text))
    except Exception:
        return False


def insert_at_caret(acc, s):
    A = atspi()
    try:
        if not A or acc.get_editable_text_iface() is None:
            return False
        pos = A.Text.get_caret_offset(acc)
        if pos < 0 or not A.EditableText.insert_text(acc, pos, s, len(s.encode("utf-8"))):
            return False
        A.Text.set_caret_offset(acc, pos + len(s))
        return True
    except Exception:
        return False


def text_now(acc):
    try:
        if acc.get_text_iface() is not None:
            T = atspi().Text
            n = T.get_character_count(acc)
            return T.get_text(acc, 0, min(n, 4000)) if n > 0 else ""
    except Exception:
        pass
    return None


def live_rect(n, t):
    A = atspi()
    try:
        e = n.acc.get_extents(A.CoordType.SCREEN)
        if e.width > 0 and e.height > 0:
            return [e.x + t.offset[0], e.y + t.offset[1], float(e.width), float(e.height)]
    except Exception:
        pass
    return n.r


def press_up(t, i, levels=4):
    """Presses a node, or the nearest ancestor that can be pressed (words inside a link or a button)."""
    cur = i
    for k in range(levels + 1):
        if cur is None:
            return False
        n = t.nodes[cur]
        if press(n.acc, n.role):
            return True
        # Up from words to the control around them, never from one control to its container.
        if n.word() or n.role in ITEM_ROLES:
            return False
        cur = n.parent
    return False


def focused_in(t):
    for i in range(len(t.nodes) - 1, -1, -1):
        n = t.nodes[i]
        if n.focused and (n.is_field() or n.editable):
            return i
    for i in range(len(t.nodes) - 1, -1, -1):
        if t.nodes[i].focused:
            return i
    return None


# =====================================================================================================================
# act: runs a list of steps in another app, with the same steps, checks and messages as the other helpers
# =====================================================================================================================

class Borrow:
    bg = os.environ.get("JARVIS_BG") != "0"
    taken = False
    prev_active = None
    cursor = None
    win = None


def take_real(w):
    """The real cursor and keyboard, with the target window in front."""
    real_input()
    if not Borrow.taken:
        progress({"ev": "borrow"})
        Borrow.taken = True
        Borrow.prev_active = _state.get("active")
        Borrow.cursor = _state.get("cursor")
        ms(300)
    if _state.get("active") != w.id:
        if not activate(w) and positions_known():
            raise RuntimeError("Couldn't bring %s to the front, so nothing was typed or clicked. Ask the user to click its window once, then try again." % w.app)
        ms(250)
        # Keys go to whatever is in front: make sure that's the target now, and never a hands-off app.
        if positions_known():
            front = resolve("front", windows())
            if front is None or front.id != w.id:
                other = front.app if front else "another app"
                off = hands_off(front.names) if front else None
                if off:
                    raise RuntimeError("Blocked for safety: %s is in front, and I never type or click in it." % off)
                raise RuntimeError("%s is in front instead of %s, so I stopped before typing into the wrong app." % (other, w.app))


def give_back():
    """Puts the user's window back in front and their pointer where it was, if a step borrowed them."""
    global _input
    if Borrow.taken:
        Borrow.taken = False
        try:
            if Borrow.bg and Borrow.prev_active and Borrow.win and Borrow.prev_active != Borrow.win.id:
                prev = next((w for w in windows() if w.id == Borrow.prev_active), None)
                if prev:
                    activate(prev)
            if Borrow.cursor and _input:
                _input.move(*Borrow.cursor)
        except Exception:
            pass
        progress({"ev": "return"})
    if _input:
        try:
            ms(60)
            _input.close()
        except Exception:
            pass
        _input = None


class StepError(Exception):
    pass


def prefix(s, n):
    return (s or "")[:n]


class Ctx:
    def __init__(self, w, target):
        self.w = w
        self.target = target
        self.done = []
        self.i = 0
        self.clicked_spot = False
        self.switched = False
        self.last_field = None  # the field a click, focus or fill step just put the cursor in
        self.t = tree_of(w, fresh=True)
        self.controls = self.t.walk(view_of(w, self.t), 260)

    def n(self):
        return self.i + 1

    def view(self):
        return view_of(self.w, self.t)

    def reread(self):
        self.t = tree_of(self.w, fresh=True)
        self.controls = self.t.walk(self.view(), 260)

    def stop(self, msg):
        out({"ok": False, "error": msg, "done": self.done})

    def el(self, s):
        k = s.get("id")
        if isinstance(k, (int, float)) and 1 <= int(k) <= len(self.controls):
            return self.controls[int(k) - 1]
        return None

    def real(self):
        try:
            take_real(self.w)
        except RuntimeError as e:
            raise StepError("Step %d: %s" % (self.n(), e))

    def real_click(self, x, y, wins=None):
        u = window_at(wins or windows(), x, y)
        if u and hands_off(u.names):
            raise StepError("Blocked for safety: that spot is on %s, and I never click in it." % hands_off(u.names))
        self.real()
        click(x, y)

    def emit_step(self, what, n=None, at=None, label="", text=None):
        d = {"ev": "step", "i": self.i, "do": what, "label": prefix(label, 60)}
        r = live_rect(n, self.t) if n is not None else None
        if r:
            d["bounds"] = r_ints(r)
        elif at:
            d["bounds"] = [int(at[0]) - 6, int(at[1]) - 6, 12, 12]
        if text is not None:
            secure = n is not None and n.password
            d["text"] = ("•" * min(len(text), 24)) if secure else prefix(text, 80)
            if secure:
                d["secure"] = True
        progress(d)

    def type_into(self, n, text):
        """Puts the cursor in a field, replaces its text and reads back what it shows. A native field takes the text
        directly; a web page's (or one that refuses) gets real keystrokes."""
        if n.r and not r_contains(self.view(), *r_mid(n.r)):
            scroll_into_view(n.acc)
            ms(300)
        focus(n.acc)
        ms(80)
        if not n.web and set_text(n.acc, text) and (text_now(n.acc) or "") == text:
            return True, text
        self.real()
        r = live_rect(n, self.t)
        if r and positions_known():
            click(r[0] + r[2] / 2, min(r[1] + r[3] / 2, r[1] + 12))
        else:
            focus(n.acc)
        ms(100)
        press_key("ctrl+a")
        missed = type_text(text, n.acc)
        if missed:
            set_text(n.acc, text)
        ms(150)
        return True, text_now(n.acc) or ""

    def field_for(self, name, drop=False):
        q = fold(name)
        if not q:
            return None
        fits = (lambda c: c[0].role in ("combo box", "push button menu", "push button", "entry") or c[0].is_field()) if drop else (lambda c: c[0].is_field())
        cands = [c for c in self.controls if fits(c) and not c[1].get("offscreen")] + [c for c in self.controls if fits(c) and c[1].get("offscreen")]

        def names(c):
            l = c[1]["label"]
            base = l.split(" (")[0]
            return [fold(s) for s in (l, base, c[0].desc, c[0].name) if fold(s)]
        for c in cands:
            if q in names(c):
                return c
        for c in cands:
            if any(nm.startswith(q) or (q.startswith(nm) and len(nm) >= 4) for nm in names(c)):
                return c
        labs = [m for m in self.t.find_text(self.view(), name, True, 8) if whole_match(m[1]["match"], m[1]["text"], name)]
        if not labs or not labs[0][0].r:
            return None
        l = labs[0][0].r
        row, under = None, None
        for c in cands:
            f = c[0].r
            if not f:
                continue
            if f[0] >= r_mid(l)[0] and f[1] <= r_mid(l)[1] <= r_max_y(f) and f[0] - r_max_x(l) < 500:
                d = f[0] - r_max_x(l)
                if row is None or d < row[0]:
                    row = (d, c)
            elif f[1] >= l[1] + 2 and f[1] - r_max_y(l) <= 60 and abs(f[0] - l[0]) <= 60:
                d = f[1] - r_max_y(l)
                if under is None or d < under[0]:
                    under = (d, c)
        best = row or under
        return best[1] if best else None

    def anchor(self, near):
        m = self.t.find_text(self.view(), near, True, 8)
        return m[0][0].r if m else None

    def click_node(self, i, t=None):
        t = t or self.t
        if press_up(t, i):
            return
        r = live_rect(t.nodes[i], t)
        if not r or not positions_known():
            raise StepError("Step %d: couldn't click that: it has no action, and this desktop doesn't say where windows are." % self.n())
        self.real_click(r[0] + r[2] / 2, r[1] + r[3] / 2)

    def find_option(self, option, exclude_i):
        """A menu item or list option with this text in the app's windows and pop-ups. Exact text first."""
        q = fold(option)
        roles = ("menu item", "list item", "table cell", "tree item", "radio menu item", "check menu item", "option", "push button", "label", "static", "link")
        trees = [self.t]
        # Pop-up lists and menus are their own frames in the same app.
        f, off = find_frame(self.w)
        try:
            app = f.get_parent() if f is not None else None
            if app is not None:
                for j in range(min(app.get_child_count(), 40)):
                    c = app.get_child_at_index(j)
                    if c is not None and c != f and _st(c, "SHOWING"):
                        trees.append(Tree(c, off, cap=1500))
        except Exception:
            pass
        pre = None
        for t in trees:
            for i, n in enumerate(t.nodes):
                if t is self.t and i == exclude_i:
                    continue
                if n.role not in roles or not (n.visible or n.role.endswith("item")):
                    continue
                for txt in (fold(x) for x in (n.name, n.desc) if x):
                    if txt == q:
                        return t, i
                    if pre is None and txt.startswith(q) and len(txt) <= len(q) + 25:
                        pre = (t, i)
        return pre

    def page_sig(self):
        t = tree_of(self.w, fresh=True)
        return "%s#" % self.w.title + ";".join("%s|%s" % (c[1]["role"], c[1]["label"]) for c in t.walk(view_of(self.w, t), 260))

    def step(self, s, what, sig_before, early):
        n = self.n()
        confirmed = s.get("confirmed") is True
        if what in ("focus", "click", "set", "press_button"):
            c = self.el(s)
            if not c:
                raise StepError("Step %d: no control with id %s. Call read_window again." % (n, s.get("id", "?")))
            node, info = c
            label = info["label"]
            pressing = what in ("click", "press_button")
            self.emit_step(what, node, None, label, s.get("text") if what == "set" else None)
            if pressing and risky(label) and not confirmed:
                raise StepError("Stopped before clicking \"%s\": it could delete, pay, send or sign out, and the user hasn't said yes to that. Tell them, and let them click it themselves." % label)
            orr = lambda d: label or d
            if what == "set":
                ok, _ = self.type_into(node, s.get("text") or "")
                if not ok:
                    raise StepError("Step %d: couldn't put the cursor in \"%s\", so nothing was typed." % (n, orr("that field")))
                self.done.append("set %s" % orr("field %s" % info["id"]))
            elif what == "focus":
                focus(node.acc)
                self.last_field = node if node.is_field() else None
                self.done.append("focused %s" % orr("field"))
            elif node.is_field():
                focus(node.acc)
                self.last_field = node
                self.done.append("clicked %s" % orr("field"))
            else:
                i = self.t.index_of(node.acc)
                if i is None or not press_up(self.t, i, 0):
                    r = live_rect(node, self.t)
                    if not r or not positions_known():
                        raise StepError("Step %d: \"%s\" has no action to press, and this desktop doesn't say where it is on screen. Use click_at from a screenshot." % (n, orr("that control")))
                    self.real_click(*r_mid(r))
                self.done.append("clicked %s" % orr("control"))
            ms(150)
            if pressing:
                self.reread()
        elif what == "click_text":
            q = (s.get("text") or "").strip()
            hit = None
            opened = ""
            boxes = [c for c in self.controls if c[1]["role"] in ("checkbox", "radio") and fold(c[1]["label"]) == fold(q) and not c[1].get("offscreen")]
            near = (s.get("near") or "").strip()
            if near:
                a = self.anchor(near)
                if not a:
                    raise StepError("Step %d: no text \"%s\" on this page to find \"%s\" near." % (n, near, q))
                allm = [m for m in self.t.find_text(self.view(), q, True, 200) if click_match(m[1]["match"])]
                best = allm[0][1]["match"] if allm else None
                same = [m for m in allm if m[1]["match"] == best]
                k = nearest_after(a, [m[0].r or [0, 0, 0, 0] for m in same])
                if k is not None:
                    hit = (self.t, same[k][2], same[k][1]["text"] or q)
                    if same[k][0].r and not r_contains(self.view(), *r_mid(same[k][0].r)):
                        scroll_into_view(same[k][0].acc)
                        ms(300)
            elif q:
                if boxes:
                    i = self.t.index_of(boxes[0][0].acc)
                    if i is not None:
                        hit = (self.t, i, boxes[0][1]["label"])
                if hit is None:
                    m = next((m for m in self.t.find_text(self.view(), q, False, 8) if click_match(m[1]["match"])), None)
                    if m:
                        hit = (self.t, m[2], m[1]["text"])
                if hit is None:
                    # Further down the page: scroll the best whole match into view.
                    m = next((m for m in self.t.find_text(self.view(), q, True, 8) if whole_match(m[1]["match"], m[1]["text"], q)), None)
                    if m and scroll_into_view(m[0].acc):
                        ms(350)
                        self.reread()
                        m = next((m for m in self.t.find_text(self.view(), q, False, 8) if click_match(m[1]["match"])), None)
                        if m:
                            hit = (self.t, m[2], m[1]["text"])
                if hit is None:
                    # An earlier step may have opened another window of this app (a dialog): look there.
                    for nw in [x for x in windows() if x.pid == self.w.pid and x.id != self.w.id][:3]:
                        t2 = tree_of(nw, fresh=True)
                        m = next((m for m in t2.find_text(view_of(nw, t2), q, False, 8) if click_match(m[1]["match"])), None)
                        if m:
                            hit = (t2, m[2], m[1]["text"])
                            opened = " (in the window that opened%s)" % (": " + nw.title if nw.title else "")
                            self.w, self.t, self.switched = nw, t2, True
                            Borrow.win = nw
                            break
            if not hit or not q:
                raise StepError("Step %d: no visible text \"%s\" in %s. Check the exact words with a screenshot or read_window." % (n, q, self.w.app))
            t, i, text = hit
            text = text or q
            if risky(text) and not confirmed:
                raise StepError("Stopped before clicking \"%s\": it could delete, pay, send or sign out, and the user hasn't said yes to that. Tell them, and let them click it themselves." % text)
            self.emit_step("click_text", t.nodes[i], None, text)
            self.click_node(i, t)
            self.done.append("clicked \"%s\"%s" % (text, opened))
            ms(200)
            self.reread()
        elif what == "type":
            # Apps mark a field focused only while their window is active: bring it forward, then look.
            self.real()
            ms(120)
            self.t = tree_of(self.w, fresh=True)
            fi = focused_in(self.t)
            fnode = self.t.nodes[fi] if fi is not None else None
            if not (fnode and (fnode.is_field() or fnode.editable)) and self.last_field is not None:
                fnode = self.last_field
            editable = bool(fnode and (fnode.is_field() or fnode.editable))
            if not editable and not self.clicked_spot:
                tip = "Use {do:'fill', field, text} to fill a field by its label." if self.controls else "This app doesn't show its fields: click_at the field (from a screenshot) as the step right before typing."
                raise StepError("Step %d: the cursor isn't in a text field, so typing would go nowhere. %s" % (n, tip))
            text = s.get("text") or ""
            before = text_now(fnode.acc) if editable else None
            self.emit_step("type", fnode, None, "", text)
            missed = type_text(text, fnode.acc if editable else None)
            if missed:
                raise StepError("Step %d: typed the rest, but couldn't type \"%s\" here (the virtual keyboard has a US layout). Use {do:'fill', field, text} for text like that." % (n, prefix(missed, 20)))
            unconfirmed = False
            if text and editable and not (fnode and fnode.password):
                ms(120)
                verdict = type_verdict(before, text_now(fnode.acc), text)
                if verdict == "dropped":
                    raise StepError("Step %d: typed, but the text field still shows \"%s\", so I stopped before the next step. Use {do:'fill', field, text} instead, or the open tool for a web address or a site's search results page." % (n, prefix(text_now(fnode.acc), 80)))
                unconfirmed = verdict == "unconfirmed"
            self.done.append("typed text (the app doesn't show its fields, so check the result on screen)" if not editable else TYPED_UNCONFIRMED if unconfirmed else "typed text")
        elif what == "fill":
            text = s.get("text") or ""
            s = dict(s)
            if s.get("id") is None:
                try:
                    s["id"] = int(str(s.get("field") or "").strip())
                except ValueError:
                    pass
            name = s.get("field") or ""
            if self.el(s) is None and self.field_for(name) is None:
                ms(300)
                self.reread()
            c = None
            near = (s.get("near") or "").strip()
            if near:
                a = self.anchor(near)
                if not a:
                    raise StepError("Step %d: no text \"%s\" on this page to find the field near." % (n, near))
                q = fold(name)
                fields = [x for x in self.t.walk(self.view(), 400) if x[0].is_field() and (not q or any(q in fold(t) for t in (x[1]["label"], x[0].desc)))]
                k = nearest_after(a, [x[0].r or [0, 0, 0, 0] for x in fields])
                c = fields[k] if k is not None else None
            c = c or self.el(s) or self.field_for(name)
            if not c:
                raise StepError("Step %d: no text field called \"%s\" here. Check its label with read_window." % (n, name))
            node, info = c
            label = info["label"] or name
            self.emit_step("fill", node, None, label, text)
            ok, shows = self.type_into(node, text)
            if not ok:
                raise StepError("Step %d: couldn't put the cursor in \"%s\", so nothing was typed." % (n, label))
            shows = (shows or "").strip()
            if node.password and shows and len(shows) != len(text):
                raise StepError("Step %d: the password field shows %d characters, not %d. Fill it again." % (n, len(shows), len(text)))
            if not node.password and node.is_field() and (shows or text) and prefix(fold(text), 40) not in fold(shows):
                if not shows and not node.editable:
                    raise StepError("Step %d: \"%s\" can't be typed in; it opens a picker. Use click_text on it, then on the choices." % (n, label))
                if shows:
                    raise StepError("Step %d: typed into \"%s\" but it shows \"%s\". If a cookie banner or pop-up covers the page, close it first (click_text its button), then fill again; otherwise check the field with read_window." % (n, label, prefix(shows, 80)))
            self.done.append("%s = \"%s\"" % (label, "••••" if node.password else prefix(shows or text, 60)))
            self.last_field = node
            self.reread()
        elif what == "choose":
            option = s.get("option") or s.get("text") or ""
            s = dict(s)
            if s.get("id") is None:
                try:
                    s["id"] = int(str(s.get("field") or "").strip())
                except ValueError:
                    pass
            name = s.get("field") or ""
            drops = [c for c in self.controls if c[1]["role"] in ("dropdown", "combo box") and not c[1].get("offscreen")]
            c = self.el(s) or self.field_for(name, drop=True) or (drops[0] if len(drops) == 1 else None)
            if not c or not option:
                raise StepError("Step %d: no dropdown called \"%s\" here, or no option given. Check with read_window." % (n, name))
            node, info = c
            label = info["label"] or name
            self.emit_step("choose", node, None, label, option)
            if risky(option) and not confirmed:
                raise StepError("Stopped before choosing \"%s\": it could delete, pay, send or sign out, and the user hasn't said yes to that." % option)
            ci = self.t.index_of(node.acc)
            # Options of a native dropdown are its children: pick one through the dropdown itself.
            picked = False
            try:
                sel = node.acc.get_selection_iface()
                if sel is not None:
                    q = fold(option)
                    stack = [node.acc]
                    seen = 0
                    while stack and not picked and seen < 600:
                        a = stack.pop()
                        seen += 1
                        for j in range(min(a.get_child_count(), 300)):
                            ch = a.get_child_at_index(j)
                            if ch is None:
                                continue
                            nm = fold(ch.get_name() or "")
                            if nm and (nm == q or (nm.startswith(q) and len(nm) <= len(q) + 25)):
                                par = ch.get_parent()
                                ps = par is not None and par.get_selection_iface() is not None
                                if ps and atspi().Selection.select_child(par, ch.get_index_in_parent()):
                                    picked = True
                                elif press(ch):
                                    picked = True
                                break
                            stack.append(ch)
            except Exception:
                pass
            if not picked:
                if not press(node.acc):
                    r = live_rect(node, self.t)
                    if r and positions_known():
                        self.real_click(*r_mid(r))
                ms(400)
                o = self.find_option(option, ci)
                if o:
                    t2, k = o
                    scroll_into_view(t2.nodes[k].acc)
                    self.click_node(k, t2)
                    picked = True
                elif node.editable or node.role == "entry":
                    self.type_into(node, option)
                    ms(500)
                    o = self.find_option(option, ci)
                    if o:
                        self.click_node(o[1], o[0])
                    else:
                        self.real()
                        press_key("return")
                    picked = True
                else:
                    self.real()
                    type_text(option)
                    ms(350)
                    press_key("return")
            ms(450)
            shows = node.name if node.role == "combo box" and not node.editable else (text_now(node.acc) or "")
            try:
                shows = (node.acc.get_name() or "") if node.role == "combo box" and not node.editable else shows
            except Exception:
                pass
            took = not shows or prefix(fold(option), 40) in fold(shows)
            showing = " (shows \"%s\")" % prefix(shows, 60) if shows else ""
            self.done.append(("chose \"%s\" in %s%s" % (option, label, showing)) if took else ("tried to choose \"%s\" in %s, but it still shows \"%s\"" % (option, label, prefix(shows, 60))))
            self.reread()
        elif what == "scroll":
            d = (s.get("direction") or "down").lower()
            count = max(1, min(30, int(s.get("amount") or 5)))
            view = self.view()
            inner = [view[0] + 4, view[1] + 4, view[2] - 8, view[3] - 8]
            p = r_mid(view)
            c = self.el(s)
            if c and c[0].r and r_contains(inner, *r_mid(c[0].r)):
                p = r_mid(c[0].r)
            elif s.get("text"):
                m = next((m for m in self.t.find_text(view, s["text"], False, 8) if m[0].r and r_contains(inner, *r_mid(m[0].r))), None)
                if m:
                    p = r_mid(m[0].r)
            dy, dx = {"up": (1, 0), "left": (0, -1), "right": (0, 1)}.get(d, (-1, 0))
            to_end = s.get("to_end") is True
            self.emit_step("scroll", None, p, "%s to the end" % d if to_end else d)
            if not positions_known():
                raise StepError("Step %d: this desktop doesn't say where windows are, so I can't scroll by wheel. Use key steps (pagedown, end) instead." % n)
            self.real()
            if to_end and d in ("up", "down"):
                deadline = time.time() + 25
                last, same, rounds = "", 0, 0
                while time.time() < deadline and same < 2:
                    for _ in range(4):
                        wheel(p[0], p[1], dy * 15)
                        ms(50)
                    ms(900)
                    t = tree_of(self.w, fresh=True)
                    sig = "|".join(page_text(t.scan_text(view_of(self.w, t))[0], 4000))
                    if sig == last:
                        same += 1
                    else:
                        same, rounds = 0, rounds + 1
                    last = sig
                more = " (more loaded %d times)" % (rounds - 1) if rounds > 2 else ""
                self.done.append("scrolled to the %s%s" % ("top" if d == "up" else "end", more))
            else:
                for _ in range(count):
                    wheel(p[0], p[1], dy, dx)
                    ms(40)
                ms(250)
                self.done.append("scrolled %s" % d)
            self.reread()
        elif what == "key":
            key = s.get("key") or ""
            self.emit_step("key", None, None, key)
            if not parse_combo(key):
                raise StepError("Step %d: unknown key %s" % (n, key))
            self.real()
            press_key(key)
            self.done.append("pressed %s" % key)
        elif what == "click_at":
            x, y = s.get("x"), s.get("y")
            if x is None or y is None:
                raise StepError("Step %d: click_at needs x and y" % n)
            gx, gy = (x, y) if s.get("global") else (self.w.r[0] + x, self.w.r[1] + y)
            self.emit_step("click_at", None, (gx, gy))
            self.real()
            click(gx, gy)
            self.done.append("clicked at %d,%d" % (int(x), int(y)))
            self.clicked_spot = True
        elif what == "wait":
            secs = max(0.0, min(5.0, float(s.get("seconds") or 0.5)))
            end = time.time() + secs
            if sig_before is not None and self.i in early:
                last, same = "", 0
                while time.time() < end:
                    now = self.page_sig()
                    if now != sig_before:
                        same = same + 1 if now == last else 0
                        if same >= 2:
                            break
                    last = now
                    ms(150)
            else:
                time.sleep(max(0.0, end - time.time()))
            self.done.append("waited")
        else:
            raise StepError("Step %d: unknown action %s" % (n, what))


def act(arg):
    try:
        plan = json.loads(arg)
    except Exception:
        fail("bad plan")
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list):
        fail("bad plan")
    target = ("window:%d" % plan["window"]) if isinstance(plan.get("window"), (int, float)) else ("app:%s" % plan["app"]) if plan.get("app") else "front"
    wins = windows()
    w = resolve(target, wins)
    if not w:
        fail("No matching window is open.")
    off = hands_off(w.names)
    if off:
        fail("Blocked for safety: I can point at things in %s, but I never type or click in it. Show the user where to click instead." % off)
    Borrow.win = w
    if not Borrow.bg:
        try:
            take_real(w)
        except RuntimeError as e:
            out({"ok": False, "error": str(e), "done": []})
    c = Ctx(w, target)
    progress({"ev": "start", "window": w.info(), "steps": len(steps)})
    dos = [str(s.get("do", "")) for s in steps]
    early = react_waits(dos)
    sig_before = None
    for i, s in enumerate(steps):
        c.i = i
        what = dos[i]
        if i + 1 in early:
            sig_before = c.page_sig()
        if what not in ("click_at", "key", "wait", "type"):
            c.clicked_spot = False
        if what not in ("click", "focus", "fill", "set", "key", "wait", "type"):
            c.last_field = None
        if what != "wait":
            # An earlier step may have switched apps (a click, alt+tab), or moved the window: check before every action.
            wins = windows()
            cur = next((x for x in wins if x.id == c.w.id), None)
            if cur:
                c.w = cur
                Borrow.win = cur
            if what == "click_at" and s.get("x") is not None and s.get("y") is not None:
                gx, gy = (s["x"], s["y"]) if s.get("global") else (c.w.r[0] + s["x"], c.w.r[1] + s["y"])
                u = window_at(wins, gx, gy)
                if u and hands_off(u.names):
                    c.stop("Blocked for safety: that spot is on %s, and I never click in it." % hands_off(u.names))
        try:
            c.step(s, what, sig_before, early)
        except StepError as e:
            c.stop(str(e))
        except RuntimeError as e:
            c.stop("Step %d: %s" % (i + 1, e))
    changing = any(d in ("click", "click_text", "press_button", "key", "click_at", "fill", "choose", "scroll", "set") for d in dos)
    if changing:
        ms(250)
        wins = windows()
        w2 = (next((x for x in wins if x.id == c.w.id), None) if c.switched else None) or resolve(c.target, wins) or c.w
        t = tree_of(w2, fresh=True)
        now = [x[1] for x in t.walk(view_of(w2, t), 260)]
        out({"ok": True, "done": c.done, "window": w2.info(), "controls": now, "texts": page_text(t.scan_text(view_of(w2, t))[0], 2000)})
    out({"ok": True, "done": c.done, "window": c.w.info()})


# =====================================================================================================================
# commands
# =====================================================================================================================

def self_test():
    checks = [
        ("terminals are hands-off", hands_off(["konsole"]) == "Konsole" and hands_off(["org.kde.konsole"]) == "Konsole"
         and hands_off(["gnome-terminal-server"]) == "GNOME Terminal" and hands_off(["com.mitchellh.ghostty"]) == "Ghostty"
         and hands_off(["kitty"]) and hands_off(["alacritty"]) and hands_off(["foot"]) and hands_off(["xterm"])),
        ("password apps are hands-off", bool(hands_off(["keepassxc"]) and hands_off(["polkit-kde-authentication-agent-1"])
                                             and hands_off(["pinentry-qt"]) and hands_off(["bitwarden"]))),
        ("system settings are hands-off", hands_off(["systemsettings"]) == "System Settings"),
        ("ordinary apps are not", hands_off(["dolphin", "org.kde.dolphin"]) is None and hands_off(["firefox"]) is None
         and hands_off(["kate"]) is None and hands_off([""]) is None),
        ("browser matches", app_matches("Google Chrome", ["chrome"], "browser") and not app_matches("Dolphin", ["dolphin"], "browser")),
        ("app by name", app_matches("Dolphin", ["dolphin", "org.kde.dolphin"], "dolphin") and app_matches("Files", ["nautilus"], "nautilus")),
        ("key combos", parse_combo("ctrl+a") == (MOD_CTRL, "a") and parse_combo("cmd+shift+t") == (MOD_CTRL | MOD_SHIFT, "t")
         and parse_combo("return") == (0, "return") and parse_combo("*") == (MOD_SHIFT, "8") and parse_combo("F5") == (0, "f5")
         and parse_combo("Page_Down") == (0, "pagedown") and parse_combo("ctrl+?") == (MOD_CTRL | MOD_SHIFT, "/")
         and parse_combo("nope") is None),
        ("key codes", EV_CODES["a"] == 30 and EV_CODES["return"] == 28 and EV_CODES["f11"] == 87 and EV_CODES["f12"] == 88
         and EV_CODES["f1"] == 59 and EV_CODES["f13"] == 183 and EV_CODES["0"] == 11),
        ("characters to keys", char_key("A") == (MOD_SHIFT, "a") and char_key("?") == (MOD_SHIFT, "/") and char_key("é") is None
         and char_key("\n") == (0, "return")),
        ("match scores", match_score("save", "save") == 0 and match_score("save as", "save") == 1 and match_score("unsaved", "save") == 2
         and match_score("mtlsvideop:speed.mp4", "speed") == 2),
        ("risky words", risky("Delete account") and risky("Send") and not risky("Sender settings") and risky("Cancel subscription")
         and not risky("Cancel") and risky("删除")),
        ("near picks the one below", nearest_after([0, 100, 50, 10], [[0, 50, 20, 10], [0, 120, 20, 10], [0, 300, 20, 10]]) == 1),
        ("ocr phrase", ocr_matches([("Save", [0, 0, 40, 10]), ("as", [45, 0, 20, 10])], "save as") == [[0, 0, 65, 10]]),
        ("ocr single char", len(ocr_matches([("sass", [0, 0, 40, 10])], "s")) == 3),
        ("type verdict", type_verdict("", "hello", "hello") == "took" and type_verdict("x", "x", "hello") == "dropped"
         and type_verdict("", "", "hi") == "unconfirmed"),
        ("kwin ids fit in a JS number", kwin_id("{968bfd06-230a-4be3-8b7c-c267437c449d}") < 2 ** 53
         and kwin_id("{968bfd06-230a-4be3-8b7c-c267437c449d}") == kwin_id("968bfd06230a4be38b7cc267437c449d")),
        ("react waits", react_waits(["click", "wait", "type", "wait"]) == [1]),
    ]
    bad = 0
    for name, ok in checks:
        print("%s %s" % ("ok" if ok else "FAIL", name))
        bad += 0 if ok else 1
    sys.exit(1 if bad else 0)


def main():
    args = sys.argv[1:]
    if not args:
        fail("no command")
    cmd = args[0]
    arg = lambda i: args[i] if i < len(args) else None
    if cmd == "--self-test":
        self_test()
    if cmd in ("trusted", "guide", "screencheck", "capture", "select", "secret-get", "secret-set", "secret-delete"):
        out({"ok": False, "unsupported": True, "error": "Not available on Linux."})
    if cmd == "windows":
        wins = windows()
        act_id = _state.get("active")
        front = next((w for w in wins if w.id == act_id), None)
        lst = []
        for w in wins[:30]:
            i = w.info()
            if front and w.pid == front.pid:
                i["frontApp"] = True
            lst.append(i)
        out({"ok": True, "windows": lst})
    if cmd == "front":
        o = {"ok": True}
        w = resolve("front")
        if w:
            o["app"] = w.app
            o["exe"] = (w.names or [""])[0]
            if w.title:
                o["title"] = w.title
        out(o)
    if cmd == "locate":
        t = arg(1)
        if not t:
            fail("usage: locate <target>")
        if t == "screen":
            out({"ok": True, "what": "screen", "bounds": r_ints(desktop_rect())})
        w = resolve(t)
        if not w:
            fail(no_window(t))
        out({"ok": True, "window": w.info()})
    if cmd == "ui":
        t = arg(1)
        w = resolve(t) if t else None
        if not w:
            fail("No matching window is open.")
        tree = tree_of(w)
        view = view_of(w, tree)
        items = [c[1] for c in tree.walk(view, 260)]
        if arg(2) == "controls":
            out({"ok": True, "window": w.info(), "controls": items})
        on, off = tree.scan_text(view)
        note = "" if items else no_controls_note(w)
        out({"ok": True, "window": w.info(), "controls": items, "texts": page_text(on, 5000), "elsewhere": offscreen_text(off, 4000), "note": note})
    if cmd == "locate-control":
        t = arg(1)
        w = resolve(t) if t else None
        try:
            k = int(arg(2) or "")
        except ValueError:
            k = None
        if not w or k is None:
            fail("usage: locate-control <target> <id>")
        items = walk(w)
        if k < 1 or k > len(items):
            fail("No control %d in %s. Read the window again." % (k, w.app))
        out({"ok": True, "window": w.info(), "control": items[k - 1][1]})
    if cmd == "refine":
        try:
            lst = json.loads(arg(1) or "")
        except Exception:
            fail("usage: refine '[[x,y,w,h],...]' [window:<id>]")
        # Fitting a guessed box to the pixels needs the window's own picture, which Wayland doesn't give: keep the guess.
        out({"ok": True, "boxes": [None for _ in lst]})
    if cmd == "ocr-find":
        t, q = arg(1), arg(2)
        if not t or q is None:
            fail("usage: ocr-find <target> <text> [all]")
        area = None
        if t != "screen":
            w = resolve(t)
            if not w:
                fail("No matching window is open.")
            area = w.r if positions_known() else None
        try:
            out({"ok": True, "matches": ocr_find(area, q, arg(3) == "all")})
        except Exception as e:
            fail(str(e))
    if cmd == "find-text":
        t, q = arg(1), arg(2)
        if not t or q is None:
            fail("usage: find-text <target> <text>")
        allw = windows()
        if t == "screen":
            wins = [w for w in allw if not w.minimized]
        elif t == "front":
            f = resolve("front", allw)
            wins = [w for w in allw if f and w.pid == f.pid]
        elif t.startswith("app:"):
            wins = [w for w in allw if app_matches(w.app, w.names, t[4:])]
        else:
            wins = [w for w in [resolve(t, allw)] if w]
        if not wins:
            fail("No matching window is open.")

        def search():
            res = []
            for z, w in enumerate(wins[:12]):
                tr = tree_of(w, fresh=True)
                for k, (_, m, _) in enumerate(tr.find_text(view_of(w, tr), q, False, 8)):
                    m = dict(m)
                    m["window"] = w.info()
                    m["rank"] = z * 100 + k
                    res.append(m)
            return res
        found = search()
        whole = lambda m: whole_match(m["match"], m["text"], q)
        if arg(3) == "scroll" and not any(whole(m) for m in found):
            for w in wins[:12]:
                tr = tree_of(w)
                m = next((m for m in tr.find_text(view_of(w, tr), q, True, 8) if whole_match(m[1]["match"], m[1]["text"], q)
                          and not (m[0].r and r_inter(view_of(w, tr), m[0].r) and m[0].visible)), None)
                if m and scroll_into_view(m[0].acc):
                    ms(350)
                    found = search()
                    break
        ql = text_fold(q.strip())
        exact = [m for m in found if text_fold(m["text"].strip()) == ql]
        rest = [m for m in found if text_fold(m["text"].strip()) != ql]
        out({"ok": True, "matches": (exact + rest)[:8]})
    if cmd == "act":
        if not arg(1):
            fail("bad plan")
        act(arg(1))
    fail("unknown command %s" % cmd)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # a bug here must still answer with JSON
        fail("hands helper error: %s" % e)
