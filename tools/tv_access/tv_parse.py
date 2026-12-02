"""Pure-Python parsers, key/app mappings and command builders for Samsung Tizen TVs."""
import base64
import json
import re
import shlex
import struct
import urllib.parse

# Built-in friendly aliases -> preferred Tizen appIds (ordered by preference).
# Dynamic lookup against `app_launcher -l` still runs so regional/model variants resolve cleanly.
APP_ALIASES = {
    'youtube': ['com.samsung.tv.cobalt-yt', '111299001912'],
    'yt': ['com.samsung.tv.cobalt-yt', '111299001912'],
    'youtubekids': ['com.samsung.tv.cobalt-ytkids'],
    'moonfin': ['MoonfinApp.moonfin'],
    'jellyfin': ['MoonfinApp.moonfin'],
    'netflix': ['org.tizen.netflix-app'],
    'prime': ['org.tizen.primevideo'],
    'primevideo': ['org.tizen.primevideo'],
    'amazon': ['org.tizen.primevideo'],
    'spotify': ['rJeHak5zRg.Spotify'],
    'tizentube': ['xvvl3S1TT1.TizenTubeStandalone'],
    'tt': ['xvvl3S1TT1.TizenTubeStandalone'],
    'disney': ['MCmYXNxgcu.DisneyPlus'],
    'disney+': ['MCmYXNxgcu.DisneyPlus'],
    'disneyplus': ['MCmYXNxgcu.DisneyPlus'],
    'browser': ['org.tizen.browser'],
    'internet': ['org.tizen.browser'],
    'web': ['org.tizen.browser'],
    'settings': ['org.tizen.menu', 'com.samsung.tv.coba.setting'],
    'menu': ['org.tizen.menu'],
    'tv': ['org.tizen.tv-viewer'],
    'livetv': ['org.tizen.tv-viewer'],
    'home': ['com.samsung.tv.csfs'],
    'smarthub': ['com.samsung.tv.csfs'],
    'source': ['com.samsung.tv.coba.source'],
    'plex': ['cdp-30.Plex'],
    'appletv': ['com.apple.atve.samsungtv.appletv'],
    'twitch': ['twitch.tv.app'],
    'steam': ['com.valvesoftware.steamlink'],
}

# Friendly key names -> Tizen tizen_key_layout.txt.tv keysyms.
KEY_ALIASES = {
    'home': 'XF86Home',
    'back': 'XF86Back',
    'return': 'Return',
    'enter': 'Return',
    'ok': 'Return',
    'select': 'Return',
    'exit': 'XF86Exit',
    'menu': 'XF86SysMenu',
    'settings': 'XF86SysMenu',
    'simplemenu': 'XF86SimpleMenu',
    'up': 'Up',
    'down': 'Down',
    'left': 'Left',
    'right': 'Right',
    'volup': 'XF86AudioRaiseVolume',
    'vol+': 'XF86AudioRaiseVolume',
    'volumeup': 'XF86AudioRaiseVolume',
    'voldown': 'XF86AudioLowerVolume',
    'vol-': 'XF86AudioLowerVolume',
    'volumedown': 'XF86AudioLowerVolume',
    'mute': 'XF86AudioMute',
    'play': 'XF86AudioPlay',
    'pause': 'XF86AudioPause',
    'stop': 'XF86AudioStop',
    'rewind': 'XF86AudioRewind',
    'rew': 'XF86AudioRewind',
    'ff': 'XF86NextChapter',
    'fastforward': 'XF86NextChapter',
    'next': 'XF86AudioNext',
    'prev': 'XF86PreviousChapter',
    'previous': 'XF86PreviousChapter',
    'power': 'XF86PowerOff',
    'poweroff': 'XF86PowerOff',
    'standby': 'XF86PowerOff',
    'sleep': 'XF86Sleep',
    'wakeup': 'XF86SoftWakeup',
    'hdmi': 'XF86Hdmi',
    'source': 'XF86Hdmi',
    'tv': 'XF86TV',
    'dtv': 'XF86DTV',
    'chup': 'XF86RaiseChannel',
    'ch+': 'XF86RaiseChannel',
    'chdown': 'XF86LowerChannel',
    'ch-': 'XF86LowerChannel',
    'guide': 'XF86ChannelGuide',
    'chlist': 'XF86ChannelList',
    'info': 'XF86Info',
    'search': 'XF86Search',
    'apps': 'XF86Apps',
    'subtitle': 'XF86Subtitle',
    'subtitles': 'XF86Subtitle',
    'cc': 'XF86Caption',
    'caption': 'XF86Caption',
    'red': 'XF86Red',
    'green': 'XF86Green',
    'yellow': 'XF86Yellow',
    'blue': 'XF86Blue',
    'netflix': 'XF86Netflix',
    'amazon': 'XF86Amazon',
    'prime': 'XF86Amazon',
    'backspace': 'BackSpace',
    'space': 'space',
    'tab': 'Tab',
    'escape': 'Escape',
    'esc': 'Escape',
}

# Essential Tizen / Samsung system apps that `tv close-bg` must never terminate.
PROTECTED_APP_IDS = frozenset({
    'com.samsung.tv.csfs',
    'org.tizen.tv-viewer',
    'org.tizen.volume-app',
    'org.tizen.function-osd',
    'org.tizen.menu',
    'org.tizen.chromium-efl.wrt-service',
    'org.tizen.litewebappservice',
    'org.tizen.ssoservice',
    'org.tizen.voice-app',
    'org.tizen.voice-client',
    'org.tizen.tts-engine-neural',
    'org.tizen.multi-assistant-service',
    'org.tizen.content-tiles-provider',
    'org.tizen.easysetup-daemon',
    'org.tizen.welcome-mode',
    'org.tizen.autofilld',
    'org.tizen.hbbtv',
    'org.tizen.hbbtv-service',
    'org.tizen.art-app',
    'com.samsung.tv.sboard-app',
    'com.samsung.tv.home.sidebar',
    'com.samsung.tv.home.media',
    'com.samsung.tv.home.art',
    'com.samsung.tv.farfieldvoice',
    'com.samsung.tv.ondevice-voice',
    'com.samsung.tv.passthru-service',
    'com.samsung.tv.ghdaemon',
    'com.samsung.tv.bixbycapsuleviewer',
    'com.samsung.tv.bixby-prov',
    'com.samsung.tv.vif',
    'com.samsung.tv.cis',
    'com.samsung.tv.multiscreen',
    'com.samsung.tv.preview-updater',
    'com.samsung.tv.iot-hub-control',
    'com.samsung.tv.mde-framework',
    'com.samsung.tv.fuzzy-search-engine',
    'com.samsung.tv.acr',
    'com.samsung.tv.aisound-app',
    'com.samsung.tv.buds-scanner',
    'com.samsung.tv.termsclient',
    'com.samsung.hitcomp',
    'ContentServiceManager',
    'comss',
    'dmr_service_app',
    'OCTVAgent1.Service',
    'xvvl3S1TT1.StandaloneService',
    'p2p-asm-UI',
    'org.tizen.ScreenMirroring-app-tv',
    'acm-watcher',
    'com.samsung.tv.glscreensaver-launcher',
    'com.samsung.tv.spotlight-ss',
})

_SYSTEM_APP_SUFFIXES = (
    '.service',
    '-service',
    '-daemon',
    '-provider',
    '-agent',
    'Service',
    '-dummy',
    '_companionapp',
    '.res',
)

_SYSTEM_APP_PREFIXES = (
    'com.samsung.tizen.',
    'com.samsung.tv.bixby',
    'com.samsung.tv.home.',
    'com.samsung.tv.coba.setting',
    'com.samsung.tv.vd-',
    'com.samsung.tv.waapp-',
    'com.samsung.tv.cis-',
    'com.samsung.tv.action-',
    'com.samsung.tv.lightweight-',
    'com.samsung.tv.tvsensor-',
    'com.samsung.tv.smartthings',
)

# Known foreground/user media apps that are always eligible for close-bg when not focused.
KNOWN_USER_APPS = frozenset({
    'com.samsung.tv.cobalt-yt',
    'com.samsung.tv.cobalt-ytkids',
    'com.samsung.tv.cobalt-yttv',
    'MoonfinApp.moonfin',
    'org.tizen.netflix-app',
    'org.tizen.primevideo',
    'org.tizen.browser',
    'rJeHak5zRg.Spotify',
    'xvvl3S1TT1.TizenTubeStandalone',
    'MCmYXNxgcu.DisneyPlus',
    'com.apple.atve.samsungtv.appletv',
    'cdp-30.Plex',
})

# Friendly names for common appIds when displaying `tv status`.
APPID_FRIENDLY_NAMES = {
    'com.samsung.tv.csfs': 'Home (Smart Hub)',
    'com.samsung.tv.spotlight-ss': 'Screensaver',
    'com.samsung.tv.glscreensaver-launcher': 'Screensaver',
    'com.samsung.tv.cobalt-yt': 'YouTube',
    'com.samsung.tv.cobalt-ytkids': 'YouTube Kids',
    'MoonfinApp.moonfin': 'Moonfin',
    'org.tizen.netflix-app': 'Netflix',
    'org.tizen.primevideo': 'Prime Video',
    'rJeHak5zRg.Spotify': 'Spotify',
    'xvvl3S1TT1.TizenTubeStandalone': 'TizenTube',
    'org.tizen.browser': 'Internet Browser',
    'org.tizen.tv-viewer': 'Live TV / Input',
    'org.tizen.menu': 'Settings',
    'MCmYXNxgcu.DisneyPlus': 'Disney+',
}

# ASCII character -> (keysym, needs_shift) for X11/Enlightenment EventKey.
_ASCII_KEYSYMS = {
    ' ': ('space', False),
    '-': ('minus', False),
    '_': ('minus', True),
    '=': ('equal', False),
    '+': ('equal', True),
    '.': ('period', False),
    '>': ('period', True),
    ',': ('comma', False),
    '<': ('comma', True),
    '/': ('slash', False),
    '?': ('slash', True),
    ';': ('semicolon', False),
    ':': ('semicolon', True),
    "'": ('apostrophe', False),
    '"': ('apostrophe', True),
    '[': ('bracketleft', False),
    '{': ('bracketleft', True),
    ']': ('bracketright', False),
    '}': ('bracketright', True),
    '\\': ('backslash', False),
    '|': ('backslash', True),
    '`': ('grave', False),
    '~': ('grave', True),
    '!': ('1', True),
    '@': ('2', True),
    '#': ('3', True),
    '$': ('4', True),
    '%': ('5', True),
    '^': ('6', True),
    '&': ('7', True),
    '*': ('8', True),
    '(': ('9', True),
    ')': ('0', True),
    '\n': ('Return', False),
    '\t': ('Tab', False),
}

_MAINSOURCE_NAMES = {
    0: 'tv/smarthub',
    1: 'dtv',
    2: 'atv',
    15: 'hdmi1',
    16: 'hdmi2',
    17: 'hdmi3',
    18: 'hdmi4',
    23: 'hdmi1',
    24: 'hdmi2',
    25: 'hdmi3',
    26: 'hdmi4',
}

_KEYSYM_RE = re.compile(r'^[A-Za-z0-9_]+$')
_YT_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')
_YT_LIST_RE = re.compile(r'^(?:PL|UU|LL|RD|OLAK5uy_)[A-Za-z0-9_-]{8,}$')


def parse_topvwins(text):
    """Parse `enlightenment_info -topvwins` output for display state and focused window."""
    display_state = None
    windows = []
    seen = set()
    for line in text.splitlines():
        s = line.strip()
        if s.startswith('Display State:'):
            display_state = s.split(':', 1)[1].strip()
            continue
        # Typical visible row:
        # 5 0x021f4dd8     18    801   1920  1080      0      0    0   O ... wrtjs
        m = re.match(
            r'^\d+\s+0x[0-9a-fA-F]+\s+\d+\s+(\d+)\s+(\d+)\s+(\d+)\s+-?\d+\s+-?\d+\s+\d+\s+([OX])\s+.*?\s(\S+)\s*$',
            s,
        )
        if not m:
            continue
        pid = int(m.group(1))
        width = int(m.group(2))
        height = int(m.group(3))
        vis = m.group(4)
        title = m.group(5)
        key = (pid, vis, title)
        if key in seen:
            continue
        seen.add(key)
        windows.append({'pid': pid, 'width': width, 'height': height, 'visible': vis == 'O', 'title': title})
    visible = [w for w in windows if w['visible']]
    fg = visible[0] if visible else (windows[0] if windows else None)
    return {
        'display_state': display_state,
        'foreground_pid': fg['pid'] if fg else None,
        'foreground_title': fg['title'] if fg else None,
        'windows': windows,
    }


def parse_running_apps(text):
    """Parse `app_launcher -S` into deduplicated list of {'app_id': str, 'pid': int}."""
    apps = []
    seen = set()
    for line in text.splitlines():
        m = re.match(r'^\s*([^\s(]+)\s+\((\d+)\)\s*$', line)
        if not m:
            continue
        app_id, pid = m.group(1), int(m.group(2))
        if (app_id, pid) in seen:
            continue
        seen.add((app_id, pid))
        apps.append({'app_id': app_id, 'pid': pid})
    return apps


def parse_installed_apps(text):
    """Parse `app_launcher -l` into list of {'label': str, 'app_id': str}."""
    apps = []
    seen = set()
    for line in text.splitlines():
        m = re.match(r"^\s*'([^']*)'\s+'([^']+)'\s*$", line)
        if not m:
            continue
        label, app_id = m.group(1), m.group(2)
        if app_id in seen:
            continue
        seen.add(app_id)
        apps.append({'label': label, 'app_id': app_id})
    return apps


def _is_auxiliary_appid(app_id):
    return any(app_id.endswith(suf) for suf in _SYSTEM_APP_SUFFIXES) or 'TestSuite' in app_id


def resolve_app_id(query, installed=None, running=None):
    """Resolve a friendly name or appId to a Tizen appId."""
    if not query or not isinstance(query, str):
        raise ValueError('App name or ID is required')
    q = query.strip()
    if not q or any(c.isspace() for c in q) and q.lower() not in APP_ALIASES and not installed:
        pass
    installed = installed or []
    running = running or []
    installed_ids = {a['app_id'] for a in installed}
    running_ids = {a['app_id'] for a in running}
    known_ids = installed_ids | running_ids

    # 1. Exact appId match in known installed/running apps
    if q in known_ids:
        return q
    # 2. Alias table (prefer an alias present on the TV if installed list is provided)
    key = re.sub(r'[\s_-]+', '', q.lower())
    candidates = APP_ALIASES.get(q.lower()) or APP_ALIASES.get(key)
    if candidates:
        if known_ids:
            for cid in candidates:
                if cid in known_ids:
                    return cid
        else:
            return candidates[0]

    # 3. Dynamic match against `app_launcher -l` labels and appIds
    ql = q.lower()
    if installed:
        exact_label = [a['app_id'] for a in installed if a['label'].lower() == ql and not _is_auxiliary_appid(a['app_id'])]
        if exact_label:
            return exact_label[0]
        prefix_label = [a['app_id'] for a in installed if a['label'].lower().startswith(ql) and not _is_auxiliary_appid(a['app_id'])]
        if prefix_label:
            return sorted(prefix_label, key=len)[0]
        sub_label = [a['app_id'] for a in installed if ql in a['label'].lower() and not _is_auxiliary_appid(a['app_id'])]
        if sub_label:
            return sorted(sub_label, key=len)[0]
        sub_id = [a['app_id'] for a in installed if ql in a['app_id'].lower() and not _is_auxiliary_appid(a['app_id'])]
        if sub_id:
            return sorted(sub_id, key=len)[0]
        # Fall back to including auxiliary entries only on exact appId/label
        exact_aux = [a['app_id'] for a in installed if a['label'].lower() == ql or a['app_id'].lower() == ql]
        if exact_aux:
            return exact_aux[0]

    # 4. If it was an alias and TV didn't have the list, or looks like a raw Tizen appId (contains '.')
    if candidates:
        return candidates[0]
    if '.' in q and re.fullmatch(r'[A-Za-z0-9._-]+', q):
        return q
    raise ValueError(f'Unknown TV app {query!r}; run `tv apps` to see installed apps')


def is_protected_system_app(app_id):
    if app_id in KNOWN_USER_APPS:
        return False
    if app_id in PROTECTED_APP_IDS:
        return True
    if any(app_id.startswith(p) for p in _SYSTEM_APP_PREFIXES):
        return True
    if any(app_id.endswith(s) for s in _SYSTEM_APP_SUFFIXES):
        return True
    return False


def decode_aul_cmdline(cmdline_text):
    """Decode Tizen AUL base64 bundle key-value entries from `/proc/<pid>/cmdline`.

    Tizen passes launch metadata as `<key> <base64-bundle>` pairs where each
    binary bundle has header `<IHHI` (`total_len, ver, type, key_len`),
    NUL-terminated key bytes, `<I` `val_len`, and NUL-terminated value bytes.
    """
    fields = {}
    if not cmdline_text:
        return fields
    tokens = cmdline_text.replace('\x00', ' ').split()
    for idx, tok in enumerate(tokens):
        if len(tok) < 16 or len(tok) % 4 != 0:
            continue
        if not re.fullmatch(r'[A-Za-z0-9+/]+=*', tok):
            continue
        try:
            raw = base64.b64decode(tok, validate=True)
        except Exception:
            continue
        if len(raw) < 16:
            continue
        total, _ver, _typ, klen = struct.unpack_from('<IHHI', raw, 0)
        if total != len(raw) or klen == 0 or 16 + klen > len(raw):
            continue
        key = raw[12:12 + klen].rstrip(b'\x00').decode('utf-8', errors='replace')
        vlen = struct.unpack_from('<I', raw, 12 + klen)[0]
        if 16 + klen + vlen > len(raw):
            continue
        val = raw[16 + klen:16 + klen + vlen].rstrip(b'\x00').decode('utf-8', errors='replace')
        if key:
            fields[key] = val
    # Also capture plain-text fallback pairs like `Preloading true` if not base64-encoded.
    for idx in range(len(tokens) - 1):
        k, v = tokens[idx], tokens[idx + 1]
        if k in ('Preloading', '__K_CONTEXT_MGR_INTERNAL_LAUNCH_TYPE', 'http://samsung.com/appcontrol/data/launch_mode'):
            if k not in fields and not re.fullmatch(r'[A-Za-z0-9+/]{16,}={0,2}', v):
                fields[k] = v
    return fields


def parse_proc_cmdlines(text):
    """Parse `<pid>\\t<cmdline>` lines into `{pid: cmdline}`."""
    result = {}
    if not text:
        return result
    for line in text.splitlines():
        if '\t' not in line:
            continue
        pid_str, cmdline = line.split('\t', 1)
        pid_str = pid_str.strip()
        if pid_str.isdigit():
            result[int(pid_str)] = cmdline
    return result


def is_preload_process(cmdline_text, has_window=False):
    """Return True if a running app PID is an untouched Tizen preload/recovery pool process.

    When a user actually opens a preloaded app, Tizen reuses its PID (keeping the
    original cmdline) and creates a top-level window in `enlightenment_info -topvwins`.
    Once `has_window` is True, the app is treated as a real user app, not a preload.
    """
    if has_window or not cmdline_text:
        return False
    fields = decode_aul_cmdline(cmdline_text)
    if fields.get('Preloading', '').lower() == 'true':
        return True
    if fields.get('__K_CONTEXT_MGR_INTERNAL_LAUNCH_TYPE', '').lower() in ('recovery', 'preload'):
        return True
    if fields.get('http://samsung.com/appcontrol/data/launch_mode', '').lower() == 'backgroundatstartup':
        return True
    if (
        fields.get('__APPFW_LAUNCH_TYPE_IDENTIFIER__', '').lower() == 'bg'
        and fields.get('__AUL_CALLER_APPID__', '') in ('org.tizen.litewebappservice', 'tvctx-manager')
    ):
        return True
    return False


def select_background_apps(running, fg_pid=None, fg_appid=None, keep=(), include=(), include_preload=False):
    """Select killable background user apps while preserving foreground, system & preload apps."""
    keep_set = set(keep)
    include_set = set(include)
    if fg_appid:
        keep_set.add(fg_appid)
    targets = []
    seen = set()
    for item in running:
        app_id = item['app_id']
        pid = item['pid']
        if app_id in seen:
            continue
        if fg_pid is not None and pid == fg_pid:
            continue
        if app_id in keep_set:
            continue
        if app_id not in include_set and is_protected_system_app(app_id):
            continue
        if not include_preload and item.get('preload') and app_id not in include_set:
            continue
        seen.add(app_id)
        targets.append(item)
    return targets


def parse_free_mem(text):
    """Parse `free -m` output."""
    result = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 7 and parts[0] == 'Mem:':
            result.update({
                'total_mb': int(parts[1]),
                'used_mb': int(parts[2]),
                'free_mb': int(parts[3]),
                'available_mb': int(parts[6]),
            })
        elif len(parts) >= 4 and parts[0] == 'Swap:':
            result.update({
                'swap_total_mb': int(parts[1]),
                'swap_used_mb': int(parts[2]),
            })
    return result


def parse_buxton_value(text):
    """Parse one `buxton2ctl get` line, returning typed Python value or None."""
    m = re.search(r'=\s*(Int32|Int64|UInt32|UInt64|Boolean|Double|String):\s*(.*)$', text, re.S)
    if not m:
        return None
    kind, raw = m.group(1), m.group(2).strip()
    if kind in ('Int32', 'Int64', 'UInt32', 'UInt64'):
        return int(raw)
    if kind == 'Boolean':
        return raw.lower() == 'true'
    if kind == 'Double':
        return float(raw)
    return raw


def parse_source_info(mainsource_text, activity_text=''):
    """Parse mainsource code and connected HDMI devices from buxton outputs."""
    code = parse_buxton_value(mainsource_text or '')
    name = _MAINSOURCE_NAMES.get(code, f'source-{code}') if isinstance(code, int) else 'unknown'
    devices = []
    raw_json = parse_buxton_value(activity_text or '')
    if isinstance(raw_json, str) and raw_json.startswith('{'):
        try:
            payload = json.loads(raw_json)
            for item in payload.get('activity', []):
                label = item.get('CECName') or item.get('DevName') or item.get('ModelName') or item.get('CDevName') or ''
                port = item.get('PortNum', 0)
                if label or port:
                    devices.append({'port': port, 'name': label, 'dev_type': item.get('DevType', 0)})
        except ValueError:
            pass
    return {'code': code, 'name': name, 'devices': devices}


def parse_pkginfo(text):
    """Parse `pkginfo --pkg <pkg>` output into lowercase keys."""
    info = {}
    for line in text.splitlines():
        if ':' not in line:
            continue
        k, v = line.split(':', 1)
        key = k.strip().lower().replace(' ', '_')
        if key:
            info[key] = v.strip()
    return info


# Samsung ALSA PCM devices used for remote/UI click sound effects (not media playback).
_EFFECT_PCM_RE = re.compile(r'/card0/pcm[28]p/|/card3/pcm0p/|/pcm\d+c/')

# Tizen OMX / GStreamer output/render threads that advance while actively playing
# and drop to ~0 voluntary context switches when playback is paused.
_RENDER_THREAD_PREFIXES = (
    'render_thread',
    'omx_outbuffer',
    'omxaudiodec',
    'OmxAudioThread',
)
_FEED_THREAD_PREFIXES = (
    'video_appsrc',
    'audio_appsrc',
)

# PulseAudio media roles that indicate real media playback (vs UI/system effects).
_MEDIA_PULSE_ROLES = frozenset({'media', 'video', 'music', 'game'})


def _parse_activity_snapshot(text):
    proc_cpu = None
    threads = {}
    for line in (text or '').splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == 'PROC_CPU' and len(parts) >= 2 and parts[1].isdigit():
            proc_cpu = int(parts[1])
        elif len(parts) >= 3 and parts[-1].isdigit():
            key = (parts[0], parts[1])
            threads[key] = int(parts[-1])
    return proc_cpu, threads


def parse_playback_activity(act1_text, act2_text):
    """Compare two `/proc/<pid>` thread/CPU snapshots separated by ~0.25s.

    Returns a dict with `sampled`, `render_threads`, `render_delta`,
    `feed_threads`, `feed_delta`, and `proc_cpu_delta`.
    """
    if not (act1_text or '').strip() or not (act2_text or '').strip():
        return {
            'sampled': False,
            'render_threads': 0,
            'render_delta': 0,
            'feed_threads': 0,
            'feed_delta': 0,
            'proc_cpu_delta': None,
        }
    cpu1, t1 = _parse_activity_snapshot(act1_text)
    cpu2, t2 = _parse_activity_snapshot(act2_text)
    render_threads = 0
    render_delta = 0
    feed_threads = 0
    feed_delta = 0
    for key, v1 in t1.items():
        if key not in t2:
            continue
        delta = max(0, t2[key] - v1)
        name = key[1]
        if name.startswith(_RENDER_THREAD_PREFIXES):
            render_threads += 1
            render_delta += delta
        elif name.startswith(_FEED_THREAD_PREFIXES):
            feed_threads += 1
            feed_delta += delta
    cpu_delta = max(0, cpu2 - cpu1) if (cpu1 is not None and cpu2 is not None) else None
    return {
        'sampled': True,
        'render_threads': render_threads,
        'render_delta': render_delta,
        'feed_threads': feed_threads,
        'feed_delta': feed_delta,
        'proc_cpu_delta': cpu_delta,
    }


def parse_pulse_sink_inputs(text):
    """Parse `corked|role|pid` lines from `pactl list sink-inputs`."""
    streams = []
    for line in (text or '').splitlines():
        if '|' not in line:
            continue
        parts = line.strip().split('|', 2)
        if len(parts) != 3:
            continue
        corked, role, pid_str = (p.strip() for p in parts)
        streams.append({
            'corked': corked.lower() == 'yes',
            'role': role.lower(),
            'pid': int(pid_str) if pid_str.isdigit() else None,
        })
    return streams


def _has_media_alsa_pcm_running(pcm_status_text):
    for line in (pcm_status_text or '').splitlines():
        if 'RUNNING' not in line:
            continue
        if _EFFECT_PCM_RE.search(line):
            continue
        return True
    return False


def assess_playback(
    fg_fds_text='',
    pcm_status_text='',
    media_ctrl_state=None,
    upnp_transport=None,
    fg_appid=None,
    fg_act1_text='',
    fg_act2_text='',
    pulse_text='',
    media_ctrl_server=None,
    running_app_ids=None,
):
    """Determine whether media is actively playing, paused, or idle on the TV.

    Distinguishes:
    - Active hardware decoding (`decoder_rendering`) vs paused open decoders
      (`decoder_paused`, where apps keep `/dev/video*` or `/dev/snd/compr*` open).
    - Active PulseAudio media playback (`pulse_media_playing`, uncorked media role)
      vs corked preload streams or transient Home/UI ALSA sound effects.
    - Bare `alsa_pcm_running` is recorded as a diagnostic signal when a non-effect
      playback PCM is running, but does NOT by itself mark `playing: True`.
    """
    signals = []
    fds = fg_fds_text or ''
    has_video_dev = bool(re.search(r'/dev/video\d+', fds))
    has_compr_audio = bool(re.search(r'/dev/snd/comprC\d+D\d+', fds))
    decoder_open = has_video_dev or has_compr_audio
    if has_video_dev:
        signals.append('video_decoder_open')
    if has_compr_audio:
        signals.append('compressed_audio_open')

    actively_decoding = False
    if decoder_open:
        act = parse_playback_activity(fg_act1_text, fg_act2_text)
        if act['sampled']:
            if act['render_threads'] > 0:
                actively_decoding = act['render_delta'] >= 5
            elif act['feed_threads'] > 0:
                actively_decoding = act['feed_delta'] >= 5
            elif act['proc_cpu_delta'] is not None:
                actively_decoding = act['proc_cpu_delta'] >= 8
            else:
                actively_decoding = True
            signals.append('decoder_rendering' if actively_decoding else 'decoder_paused')
        else:
            # Backwards-compatible fallback when caller did not sample activity.
            actively_decoding = True

    pulse_streams = parse_pulse_sink_inputs(pulse_text)
    pulse_media_playing = any(
        (not s['corked']) and s['role'] in _MEDIA_PULSE_ROLES
        for s in pulse_streams
    )
    if pulse_media_playing:
        signals.append('pulse_media_playing')

    if _has_media_alsa_pcm_running(pcm_status_text):
        signals.append('alsa_pcm_running')

    upnp_playing = upnp_transport == 'PLAYING'
    if upnp_playing:
        signals.append('upnp_playing')

    # Tizen media-controller playback_state: 1=PLAYING, 2=PAUSED, 3=STOPPED.
    # Ignore stale buxton state if we know the recorded server app is not running.
    mc_server_running = True
    if media_ctrl_server and running_app_ids is not None:
        mc_server_running = media_ctrl_server in running_app_ids
    mc_playing = (media_ctrl_state == 1) and mc_server_running
    if mc_playing:
        signals.append('media_controller_playing')

    decoder_active = bool(decoder_open and actively_decoding)
    playing = bool(decoder_active or pulse_media_playing or upnp_playing or mc_playing)
    paused = bool(decoder_open and not playing)
    state = 'playing' if playing else ('paused' if paused else 'idle')
    return {
        'playing': playing,
        'state': state,
        'paused': paused,
        'decoder_open': decoder_open,
        'decoder_active': decoder_active,
        'signals': signals,
    }


def resolve_key_name(token):
    """Map a friendly key alias or raw Tizen keysym to a validated keysym string."""
    if not token or not isinstance(token, str):
        raise ValueError('Key name cannot be empty')
    raw = token.strip()
    mapped = KEY_ALIASES.get(raw.lower())
    if mapped:
        return mapped
    if len(raw) == 1 and raw.isdigit():
        return raw
    if not _KEYSYM_RE.fullmatch(raw):
        raise ValueError(f'Invalid key name: {token!r}')
    return raw


def expand_key_macro(tokens):
    """Parse key macro tokens like ['home', 'Down*3', 'sleep:0.5', 'ok'].

    Returns list of ('key', keysym) or ('sleep', float_seconds).
    """
    if not tokens:
        raise ValueError('At least one key token is required')
    steps = []
    for token in tokens:
        if token.startswith('sleep:'):
            raw_delay = token[6:]
            if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', raw_delay):
                raise ValueError(f'Invalid sleep delay: {token!r}')
            delay = float(raw_delay)
            if delay < 0 or delay > 60:
                raise ValueError(f'Sleep delay out of range (0-60s): {token!r}')
            steps.append(('sleep', delay))
            continue
        if '*' in token:
            name_part, count_part = token.rsplit('*', 1)
            if not re.fullmatch(r'[1-9][0-9]?', count_part):
                raise ValueError(f'Invalid key repeat count (1-99): {token!r}')
            count = int(count_part)
        else:
            name_part, count = token, 1
        keysym = resolve_key_name(name_part)
        for _ in range(count):
            steps.append(('key', keysym))
    return steps


def build_key_macro_shell(steps, key_delay=0.25):
    """Build a single-roundtrip shell script sending Enlightenment key events."""
    if not 0.0 <= key_delay <= 10.0:
        raise ValueError('key_delay must be 0–10 seconds')
    dbus = (
        'dbus-send --system --type=method_call --print-reply '
        '--dest=org.enlightenment.wm /org/enlightenment/wm '
        'org.enlightenment.wm.Test.EventKey'
    )
    parts = []
    for idx, (kind, val) in enumerate(steps):
        if kind == 'sleep':
            parts.append(f'sleep {val:g}')
        else:
            q = shlex.quote(val)
            parts.append(f'{dbus} uint32:1 string:{q} >/dev/null')
            parts.append(f'{dbus} uint32:0 string:{q} >/dev/null')
            # Add inter-key delay unless this is the last step or followed by an explicit sleep
            if key_delay > 0 and idx + 1 < len(steps) and steps[idx + 1][0] != 'sleep':
                parts.append(f'sleep {key_delay:g}')
    parts.append('printf "ok\\n"')
    return '\n'.join(parts)


def text_to_keysym_events(text):
    """Convert printable ASCII text into (event_type, keysym) pairs (1=down, 0=up)."""
    if not isinstance(text, str) or not text:
        raise ValueError('Text must be a non-empty string')
    events = []
    for ch in text:
        if 'a' <= ch <= 'z' or '0' <= ch <= '9':
            sym, shift = ch, False
        elif 'A' <= ch <= 'Z':
            sym, shift = ch.lower(), True
        elif ch in _ASCII_KEYSYMS:
            sym, shift = _ASCII_KEYSYMS[ch]
        else:
            raise ValueError(f'Unsupported character for TV key input: {ch!r} (ASCII only)')
        if shift:
            events.append((1, 'Shift_L'))
        events.append((1, sym))
        events.append((0, sym))
        if shift:
            events.append((0, 'Shift_L'))
    return events


def build_text_input_shell(text, submit=False, clear=0, char_delay=0.05):
    """Build a batched shell script typing ASCII text via Enlightenment EventKey."""
    if not 0 <= clear <= 200:
        raise ValueError('clear count must be 0–200')
    dbus = (
        'dbus-send --system --type=method_call --print-reply '
        '--dest=org.enlightenment.wm /org/enlightenment/wm '
        'org.enlightenment.wm.Test.EventKey'
    )
    lines = []
    for _ in range(clear):
        lines.append(f'{dbus} uint32:1 string:BackSpace >/dev/null')
        lines.append(f'{dbus} uint32:0 string:BackSpace >/dev/null')
    events = text_to_keysym_events(text) if text else []
    for ev_type, sym in events:
        lines.append(f'{dbus} uint32:{ev_type} string:{shlex.quote(sym)} >/dev/null')
        if ev_type == 0 and sym != 'Shift_L' and char_delay > 0:
            lines.append(f'sleep {char_delay:g}')
    if submit:
        lines.append(f'{dbus} uint32:1 string:Return >/dev/null')
        lines.append(f'{dbus} uint32:0 string:Return >/dev/null')
    lines.append('printf "ok\\n"')
    return '\n'.join(lines)


def build_youtube_url(target, mode='auto'):
    """Build a Cobalt-compatible YouTube TV URL for video, playlist, or search."""
    if not target or not isinstance(target, str) or not target.strip():
        raise ValueError('YouTube target cannot be empty')
    raw = target.strip()
    if mode == 'search':
        return 'https://www.youtube.com/tv?' + urllib.parse.urlencode({'vq': raw})
    if mode == 'playlist':
        if raw.startswith(('http://', 'https://')):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
            pid = (qs.get('list') or [''])[0]
            if not pid:
                raise ValueError(f'No playlist ID (?list=...) found in URL: {raw}')
            return 'https://www.youtube.com/tv?' + urllib.parse.urlencode({'list': pid})
        return 'https://www.youtube.com/tv?' + urllib.parse.urlencode({'list': raw})
    if mode == 'url':
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            raise ValueError(f'Invalid URL: {raw}')
        return raw

    # Auto-detect: URL, video ID, playlist ID, or fallback to search
    if raw.startswith(('http://', 'https://')):
        parsed = urllib.parse.urlparse(raw)
        host = parsed.netloc.lower()
        qs = urllib.parse.parse_qs(parsed.query)
        video_id = None
        if host in ('youtu.be', 'www.youtu.be'):
            video_id = parsed.path.strip('/').split('/')[0] or None
        elif 'youtube.com' in host:
            if parsed.path.startswith(('/shorts/', '/live/', '/embed/')):
                parts = [p for p in parsed.path.split('/') if p]
                if len(parts) >= 2:
                    video_id = parts[1]
            elif 'v' in qs:
                video_id = qs['v'][0]
        if video_id:
            params = {'v': video_id}
            if 'list' in qs:
                params['list'] = qs['list'][0]
            if 't' in qs:
                params['t'] = qs['t'][0]
            return 'https://www.youtube.com/watch?' + urllib.parse.urlencode(params)
        if 'list' in qs:
            return 'https://www.youtube.com/tv?' + urllib.parse.urlencode({'list': qs['list'][0]})
        if 'search_query' in qs:
            return 'https://www.youtube.com/tv?' + urllib.parse.urlencode({'vq': qs['search_query'][0]})
        if 'vq' in qs:
            return 'https://www.youtube.com/tv?' + urllib.parse.urlencode({'vq': qs['vq'][0]})
        return raw

    if _YT_ID_RE.fullmatch(raw):
        return f'https://www.youtube.com/watch?v={raw}'
    if _YT_LIST_RE.fullmatch(raw):
        return 'https://www.youtube.com/tv?' + urllib.parse.urlencode({'list': raw})
    return 'https://www.youtube.com/tv?' + urllib.parse.urlencode({'vq': raw})


def extract_appid_from_title(title):
    """Extract a Tizen appId from a binary path title like `/usr/apps/<appid>/bin/...`."""
    if not title or not isinstance(title, str):
        return None
    m = re.match(r'^/(?:opt/)?usr/apps/([^/\s]+)/', title.strip())
    return m.group(1) if m else None


def build_youtube_launch_shell(url, app_id='com.samsung.tv.cobalt-yt', cold_retry_delay=4.0):
    """Build the verified Cobalt `launch_app ... PAYLOAD` command.

    On cold start, Cobalt boots to the YouTube Home screen and can ignore the
    initial PAYLOAD; when the app is not already running, wait briefly for
    Cobalt to initialize and re-deliver the deep link so playback/search opens.
    """
    payload = json.dumps({'values': url}, separators=(',', ':'))
    q_app = shlex.quote(app_id)
    q_payload = shlex.quote(payload)
    launch = f'launch_app {q_app} PAYLOAD {q_payload}'
    if cold_retry_delay <= 0:
        return launch
    return (
        f'if app_launcher -S 2>/dev/null | grep -Fq {q_app}; then\n'
        f'  {launch}\n'
        f'else\n'
        f'  {launch}\n'
        f'  sleep {cold_retry_delay:g}\n'
        f'  {launch}\n'
        f'fi'
    )
