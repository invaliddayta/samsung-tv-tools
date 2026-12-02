#!/usr/bin/env python3
"""Unified fast CLI for Samsung Tizen TV control over persistent SDB + LAN APIs."""
import argparse
import hashlib
import html
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

import shot_check
from sdb_direct import SDBError, busy_hint
import tv_config
import tv_http
import tv_jellyfin
import tv_moonfin
import tv_parse
import tv_sdb
import tv_session

STATUS_SCRIPT = r"""
TOP=$(enlightenment_info -topvwins 2>/dev/null || true)
printf '%s\n' "$TOP"
printf '\n===SECTION:APPS===\n'
APPS=$(app_launcher -S 2>/dev/null || true)
printf '%s\n' "$APPS"
printf '\n===SECTION:CMDLINES===\n'
printf '%s\n' "$APPS" | sed -n 's/.*(\([0-9][0-9]*\)).*/\1/p' | sort -u | while read -r p; do
    if [ -r "/proc/$p/cmdline" ]; then
        printf '%s\t' "$p"
        tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null
        printf '\n'
    fi
done
printf '\n===SECTION:MEM===\n'
free -m 2>/dev/null || true
printf '\n===SECTION:SOURCE===\n'
buxton2ctl get system db/emp/mainsource 2>/dev/null || true
printf '\n===SECTION:ACTIVITY===\n'
buxton2ctl get system db/device-detector-service/source-activity 2>/dev/null || true
printf '\n===SECTION:MEDIACTRL===\n'
buxton2ctl get system db/media-controller/latest_server/name 2>/dev/null || true
buxton2ctl get system db/media-controller/latest_server/playback_state 2>/dev/null || true
printf '\n===SECTION:PULSE===\n'
XDG_RUNTIME_DIR=/run/pulse pactl list sink-inputs 2>/dev/null | awk '
  /^Sink Input #/ { if (in_blk) printf "%s|%s|%s\n", corked, role, pid; in_blk=1; corked=""; role=""; pid="" }
  /^[[:space:]]*Corked:/ { corked=$2 }
  /media\.role = / { gsub(/"/, "", $3); role=$3 }
  /application\.process\.id = / { gsub(/"/, "", $3); pid=$3 }
  END { if (in_blk) printf "%s|%s|%s\n", corked, role, pid }
' || true
printf '\n===SECTION:PCM===\n'
grep -rn 'RUNNING' /proc/asound/card*/pcm*p/sub*/status 2>/dev/null || true
printf '\n===SECTION:FGFDS===\n'
FG_PID=$(printf '%s\n' "$TOP" | awk '$10 == "O" {print $4; exit}')
FG_FDS=""
if [ -n "$FG_PID" ] && [ -d "/proc/$FG_PID/fd" ]; then
    FG_FDS=$(ls -l "/proc/$FG_PID/fd" 2>/dev/null | grep -E '/dev/(video|snd/compr)' || true)
    printf '%s\n' "$FG_FDS"
fi
if [ -n "$FG_FDS" ]; then
    printf '\n===SECTION:FGACT1===\n'
    awk '{print "PROC_CPU", $14+$15}' "/proc/$FG_PID/stat" 2>/dev/null || true
    awk '
      /^Name:/ { n=$2 }
      /^voluntary_ctxt_switches:/ {
        if (n ~ /^(render_thread|omx_outbuffer|omxaudiodec|OmxAudioThread|video_appsrc|audio_appsrc)/)
          print FILENAME, n, $2
      }
    ' /proc/$FG_PID/task/*/status 2>/dev/null || true
    sleep 0.25
    printf '\n===SECTION:FGACT2===\n'
    awk '{print "PROC_CPU", $14+$15}' "/proc/$FG_PID/stat" 2>/dev/null || true
    awk '
      /^Name:/ { n=$2 }
      /^voluntary_ctxt_switches:/ {
        if (n ~ /^(render_thread|omx_outbuffer|omxaudiodec|OmxAudioThread|video_appsrc|audio_appsrc)/)
          print FILENAME, n, $2
      }
    ' /proc/$FG_PID/task/*/status 2>/dev/null || true
fi
""".strip()


class TVClient:
    """Thin execution facade over tv_session (fast) or tv_sdb (one-shot fallback)."""

    def __init__(self, host, use_session=True, timeout=45):
        self.host = host
        self.use_session = use_session and os.environ.get('TV_NO_SESSION') != '1'
        self.timeout = timeout

    def run(self, command, timeout=None):
        t = timeout if timeout is not None else self.timeout
        if self.use_session:
            code, out, err, _flags = tv_session.execute(self.host, command, timeout=t)
        else:
            code, out, err, _flags = tv_sdb.execute(self.host, command, timeout=t)
        return code, out.decode('utf-8', errors='replace'), err.decode('utf-8', errors='replace')

    def pull(self, remote_path, timeout=60):
        if self.use_session:
            return tv_session.pull_file(self.host, remote_path, timeout=timeout)
        # Chunked base64 fallback when session is disabled
        code, info_out, err = self.run(
            f'n=$(wc -c < {shlex.quote(remote_path)}) && s=$(sha256sum < {shlex.quote(remote_path)}) && printf "%s %s\\n" "$n" "${{s%% *}}"',
            timeout=15,
        )
        if code != 0:
            raise RuntimeError(f'Remote file stat failed: {err}')
        n_str, digest = info_out.strip().split()[:2]
        total = int(n_str)
        chunk = 524288
        buf = bytearray()
        offset = 0
        import base64
        while offset < total:
            skip = offset // chunk
            c, b64, e = self.run(
                f'dd if={shlex.quote(remote_path)} bs={chunk} skip={skip} count=1 2>/dev/null | base64',
                timeout=20,
            )
            if c != 0:
                raise RuntimeError(f'Chunk pull failed at {offset}: {e}')
            part = base64.b64decode(b64)
            buf.extend(part)
            offset += len(part)
            if not part:
                break
        if len(buf) != total or hashlib.sha256(buf).hexdigest() != digest:
            raise RuntimeError('Pulled file size/SHA-256 mismatch')
        return bytes(buf)

    def push(self, data, remote_path, mode=0o644, timeout=120):
        tv_session.push_file(self.host, data, remote_path, mode=mode, timeout=timeout)


def _split_sections(text):
    sections = {'TOP': ''}
    current = 'TOP'
    buf = []
    for line in text.splitlines():
        if line.startswith('===SECTION:') and line.endswith('==='):
            sections[current] = '\n'.join(buf)
            current = line[len('===SECTION:'):-3]
            buf = []
        else:
            buf.append(line)
    sections[current] = '\n'.join(buf)
    return sections


def _run_ocr(image_path):
    if not shutil.which('tesseract'):
        return None
    res = subprocess.run(
        ['tesseract', str(image_path), 'stdout', '--psm', '11'],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        return None
    lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    return '\n'.join(lines)


def capture_screenshot(client, out_path=None, full=False, ocr=False):
    """Capture compositor PNG via fast session pull, verify SHA-256, resize/OCR."""
    if not out_path:
        default_dir = Path('/tmp/tv-shot')
        default_dir.mkdir(parents=True, exist_ok=True)
        out_path = str(default_dir / f'{time.strftime("%Y%m%d-%H%M%S")}.png')
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    remote_dir = f'/tmp/tv-shot.{os.getpid()}.{int(time.time() * 1000)}'
    capture_cmd = (
        f'd={shlex.quote(remote_dir)}\n'
        'umask 077\n'
        'mkdir "$d" || exit 2\n'
        'enlightenment_info -dump_screen -p "$d/" -n capture.png </dev/null >/dev/null 2>&1 &\n'
        'p=$!; i=0\n'
        'while kill -0 "$p" 2>/dev/null && [ "$i" -lt 8 ]; do sleep 0.5; i=$((i+1)); done\n'
        'if kill -0 "$p" 2>/dev/null; then kill -9 "$p" 2>/dev/null; wait "$p" 2>/dev/null; rm -rf "$d"; exit 3; fi\n'
        'wait "$p" 2>/dev/null || true\n'
        '[ -s "$d/capture.png" ] || { rm -rf "$d"; exit 3; }\n'
        'n=$(wc -c < "$d/capture.png") || exit 4\n'
        '[ "$n" -le 33554432 ] || { rm -rf "$d"; exit 4; }\n'
        'sum=$(sha256sum < "$d/capture.png") || exit 4\n'
        'printf "%s %s\\n" "$n" "${sum%% *}"\n'
    )
    try:
        code, info_out, err = client.run(capture_cmd, timeout=15)
        if code != 0:
            raise RuntimeError(f'Screenshot capture failed (exit {code}): {err or info_out}')
        parts = info_out.strip().split()
        if len(parts) != 2:
            raise RuntimeError(f'Invalid capture metadata from TV: {info_out!r}')
        expected_size = int(parts[0])
        expected_sha = parts[1]
        data = client.pull(f'{remote_dir}/capture.png', timeout=30)
        if len(data) != expected_size or hashlib.sha256(data).hexdigest() != expected_sha:
            raise RuntimeError('Screenshot size or SHA-256 mismatch')
    finally:
        try:
            client.run(f'rm -rf {shlex.quote(remote_dir)}', timeout=10)
        except Exception:
            pass

    with tempfile.TemporaryDirectory(dir=dest.parent, prefix='.tv-shot.') as stage:
        raw_file = Path(stage) / 'raw.png'
        raw_file.write_bytes(data)
        inspect = shot_check.inspect_png(data)
        blank_frame = bool(inspect and inspect.get('blank_frame'))
        blank_reason = inspect.get('blank_reason') if inspect else None
        visible_fraction = inspect.get('visible_fraction') if inspect else None
        warnings = []
        if inspect and inspect.get('warning'):
            warnings.append(inspect['warning'])
        ocr_text = _run_ocr(raw_file) if ocr else None
        ocr_empty = bool(ocr and not ocr_text)
        if ocr:
            if ocr_text is None:
                warnings.append('OCR failed or tesseract is unavailable on PATH')
            elif not ocr_text:
                if blank_frame:
                    warnings.append('OCR found no text (blank/protected DRM frame — video plane is not captured)')
                else:
                    warnings.append('OCR found no readable text in screenshot')
        out_staged = Path(stage) / dest.name
        if full:
            shutil.copy2(raw_file, out_staged)
        else:
            if shutil.which('magick'):
                subprocess.run(['magick', str(raw_file), '-resize', '960x', str(out_staged)], check=True)
            elif shutil.which('nix'):
                subprocess.run(['nix', 'shell', 'nixpkgs#imagemagick', '-c', 'magick', str(raw_file), '-resize', '960x', str(out_staged)], check=True)
            else:
                shutil.copy2(raw_file, out_staged)
        os.replace(out_staged, dest)

    return {
        'path': str(dest),
        'raw_bytes': len(data),
        'full': full,
        'blank_frame': blank_frame,
        'blank_reason': blank_reason,
        'visible_fraction': visible_fraction,
        'warning': warnings[0] if warnings else None,
        'warnings': warnings,
        'ocr': ocr_text,
        'ocr_empty': ocr_empty,
    }


def _annotate_preload(running, wins, cmdlines_text=''):
    """Mark each running app dict with `preload: bool` using cmdline + window presence."""
    window_pids = {w['pid'] for w in (wins or {}).get('windows', [])}
    cmdlines = tv_parse.parse_proc_cmdlines(cmdlines_text)
    annotated = []
    for item in running:
        pid = item['pid']
        preload = tv_parse.is_preload_process(cmdlines.get(pid, ''), has_window=(pid in window_pids))
        entry = dict(item)
        entry['preload'] = preload
        annotated.append(entry)
    return annotated


def collect_status(client, include_shot=False, shot_path=None, include_ocr=False):
    """Collect power, foreground app, volume/mute, input source, playback & RAM."""
    t0 = time.monotonic()
    info = tv_http.get_device_info(client.host, timeout=2.0)
    dev = (info or {}).get('device') or {}
    power = str(dev.get('PowerState') or '').lower() or ('off' if info is None else 'unknown')
    volume = tv_http.get_volume(client.host, timeout=1.5) if info is not None else None
    mute = tv_http.get_mute(client.host, timeout=1.5) if info is not None else None
    transport = tv_http.get_transport_state(client.host, timeout=1.5) if info is not None else None

    result = {
        'host': client.host,
        'power': power,
        'model': dev.get('modelName'),
        'name': html.unescape(dev['name']) if isinstance(dev.get('name'), str) else dev.get('name'),
        'wifi_mac': dev.get('wifiMac'),
        'volume': volume,
        'mute': mute,
        'transport_state': transport,
        'sdb_reachable': False,
        'display_state': None,
        'foreground_app': None,
        'foreground_name': None,
        'foreground_pid': None,
        'foreground_title': None,
        'source': None,
        'playing': False,
        'playback': {
            'playing': False,
            'state': 'idle',
            'paused': False,
            'decoder_open': False,
            'decoder_active': False,
            'signals': [],
        },
        'memory': {},
        'running_user_apps': [],
        'preloaded_apps': [],
    }

    if power == 'off':
        result['elapsed_ms'] = round((time.monotonic() - t0) * 1000, 1)
        return result

    try:
        code, out, _ = client.run(STATUS_SCRIPT, timeout=15)
        if code == 0:
            result['sdb_reachable'] = True
            sec = _split_sections(out)
            wins = tv_parse.parse_topvwins(sec.get('TOP', ''))
            running = _annotate_preload(
                tv_parse.parse_running_apps(sec.get('APPS', '')),
                wins,
                sec.get('CMDLINES', ''),
            )
            pid_map = {a['pid']: a['app_id'] for a in running}
            fg_pid = wins.get('foreground_pid')
            fg_appid = pid_map.get(fg_pid) or tv_parse.extract_appid_from_title(wins.get('foreground_title'))
            result['display_state'] = wins.get('display_state')
            result['foreground_pid'] = fg_pid
            result['foreground_title'] = wins.get('foreground_title')
            result['foreground_app'] = fg_appid
            result['foreground_name'] = tv_parse.APPID_FRIENDLY_NAMES.get(fg_appid, fg_appid or wins.get('foreground_title'))
            result['memory'] = tv_parse.parse_free_mem(sec.get('MEM', ''))
            result['source'] = tv_parse.parse_source_info(sec.get('SOURCE', ''), sec.get('ACTIVITY', ''))
            mc_lines = sec.get('MEDIACTRL', '').splitlines()
            mc_server = tv_parse.parse_buxton_value(mc_lines[0]) if mc_lines else None
            mc_state = tv_parse.parse_buxton_value(mc_lines[1]) if len(mc_lines) > 1 else None
            running_ids = {a['app_id'] for a in running}
            playback = tv_parse.assess_playback(
                fg_fds_text=sec.get('FGFDS', ''),
                pcm_status_text=sec.get('PCM', ''),
                media_ctrl_state=mc_state,
                upnp_transport=transport,
                fg_appid=fg_appid,
                fg_act1_text=sec.get('FGACT1', ''),
                fg_act2_text=sec.get('FGACT2', ''),
                pulse_text=sec.get('PULSE', ''),
                media_ctrl_server=mc_server,
                running_app_ids=running_ids,
            )
            result['playback'] = playback
            result['playing'] = playback['playing']
            non_system = [a for a in running if not tv_parse.is_protected_system_app(a['app_id'])]
            result['running_user_apps'] = [a['app_id'] for a in non_system if not a['preload']]
            result['preloaded_apps'] = [a['app_id'] for a in non_system if a['preload']]
    except (SDBError, OSError, TimeoutError, RuntimeError) as error:
        result['sdb_error'] = str(error)

    if (include_shot or include_ocr) and result['sdb_reachable']:
        result['screenshot'] = capture_screenshot(client, out_path=shot_path, full=False, ocr=include_ocr)

    result['elapsed_ms'] = round((time.monotonic() - t0) * 1000, 1)
    return result


def _ensure_idle_if_requested(client, args):
    if not getattr(args, 'if_idle', False):
        return
    st = collect_status(client)
    if st.get('playing'):
        sigs = ', '.join(st['playback'].get('signals') or [])
        raise SystemExit(
            f'Refusing action (--if-idle): TV is actively playing in {st.get("foreground_name")} ({sigs})'
        )


def _emit(data, as_json, human_fn):
    if as_json:
        print(json.dumps(data, indent=2))
    else:
        human_fn(data)


def _format_status(st):
    print(f"Power:      {st['power']} (display: {st.get('display_state') or 'n/a'})")
    if st.get('foreground_name'):
        app_detail = f" [{st['foreground_app']}]" if st.get('foreground_app') and st['foreground_app'] != st['foreground_name'] else ''
        print(f"Foreground: {st['foreground_name']}{app_detail} (pid={st.get('foreground_pid')})")
    vol = st.get('volume')
    mute = st.get('mute')
    if vol is not None or mute is not None:
        m_str = 'muted' if mute else 'unmuted'
        print(f"Audio:      volume={vol if vol is not None else '?'} ({m_str})")
    src = st.get('source') or {}
    if src:
        devs = ', '.join(f"HDMI{d['port']}:{d['name']}" for d in src.get('devices', []) if d.get('name'))
        extra = f' (connected: {devs})' if devs else ''
        print(f"Input:      {src.get('name', 'unknown')} (code={src.get('code')}){extra}")
    pb = st.get('playback') or {}
    sigs = ', '.join(pb.get('signals') or []) or 'none'
    state_tag = ' [paused]' if pb.get('paused') else ''
    print(f"Playing:    {'yes' if st.get('playing') else 'no'}{state_tag} (signals: {sigs})")
    mem = st.get('memory') or {}
    if mem:
        print(f"Memory:     {mem.get('available_mb', '?')} MB available / {mem.get('total_mb', '?')} MB total (swap used {mem.get('swap_used_mb', '?')} MB)")
    if st.get('running_user_apps'):
        print(f"User apps:  {', '.join(st['running_user_apps'])}")
    if st.get('preloaded_apps'):
        print(f"Preloaded:  {', '.join(st['preloaded_apps'])}")
    shot = st.get('screenshot')
    if shot:
        print(f"Screenshot: {shot['path']} ({shot['raw_bytes']} bytes)")
        for warn in (shot.get('warnings') or ([shot['warning']] if shot.get('warning') else [])):
            print(f"Warning:    {warn}", file=sys.stderr)
        if shot.get('ocr'):
            print('OCR:\n' + shot['ocr'])
    print(f"Latency:    {st.get('elapsed_ms')} ms")


def _get_installed_and_running(client):
    c, out, _ = client.run('app_launcher -l 2>/dev/null; printf "\\n===RUN===\\n"; app_launcher -S 2>/dev/null', timeout=15)
    if c != 0:
        return [], []
    parts = out.split('===RUN===', 1)
    installed = tv_parse.parse_installed_apps(parts[0])
    running = tv_parse.parse_running_apps(parts[1] if len(parts) > 1 else '')
    return installed, running


def cmd_status(client, args):
    st = collect_status(
        client,
        include_shot=bool(args.shot or args.ocr),
        shot_path=args.shot if isinstance(args.shot, str) and args.shot != '__auto__' else None,
        include_ocr=bool(args.ocr),
    )
    _emit(st, args.json, _format_status)
    return 0


def cmd_apps(client, args):
    if args.running:
        script = (
            'enlightenment_info -topvwins 2>/dev/null || true\n'
            'printf "\\n===SECTION:APPS===\\n"\n'
            'APPS=$(app_launcher -S 2>/dev/null || true)\n'
            'printf "%s\\n" "$APPS"\n'
            'printf "\\n===SECTION:CMDLINES===\\n"\n'
            'printf "%s\\n" "$APPS" | sed -n "s/.*(\\([0-9][0-9]*\\)).*/\\1/p" | sort -u | while read -r p; do\n'
            '    if [ -r "/proc/$p/cmdline" ]; then\n'
            '        printf "%s\\t" "$p"; tr "\\0" " " < "/proc/$p/cmdline" 2>/dev/null; printf "\\n"\n'
            '    fi\n'
            'done\n'
        )
        c, out, err = client.run(script, timeout=15)
        if c != 0:
            raise RuntimeError(f'Failed to list running apps: {err or out}')
        sec = _split_sections(out)
        wins = tv_parse.parse_topvwins(sec.get('TOP', ''))
        running = _annotate_preload(
            tv_parse.parse_running_apps(sec.get('APPS', '')),
            wins,
            sec.get('CMDLINES', ''),
        )
        items = [
            {
                'app_id': a['app_id'],
                'pid': a['pid'],
                'system': tv_parse.is_protected_system_app(a['app_id']),
                'preload': a['preload'],
            }
            for a in running
            if args.all or not tv_parse.is_protected_system_app(a['app_id'])
        ]
    else:
        installed, running = _get_installed_and_running(client)
        running_map = {a['app_id']: a['pid'] for a in running}
        items = [
            {
                'label': a['label'],
                'app_id': a['app_id'],
                'running_pid': running_map.get(a['app_id']),
            }
            for a in installed
            if args.all or not tv_parse.is_protected_system_app(a['app_id'])
        ]
    def show(rows):
        for r in rows:
            if 'pid' in r:
                tags = []
                if r.get('system'):
                    tags.append('[sys]')
                if r.get('preload'):
                    tags.append('[preload]')
                tag_str = (' ' + ' '.join(tags)) if tags else ''
                print(f"{r['app_id']:<40} pid={r['pid']}{tag_str}")
            else:
                run_tag = f" (running pid={r['running_pid']})" if r['running_pid'] else ''
                print(f"{r['label'] or '-':<32} {r['app_id']}{run_tag}")
    _emit(items, args.json, show)
    return 0


def cmd_launch(client, args):
    _ensure_idle_if_requested(client, args)
    installed, running = _get_installed_and_running(client)
    app_id = tv_parse.resolve_app_id(args.app, installed=installed, running=running)
    c, out, err = client.run(f'app_launcher -s {shlex.quote(app_id)}', timeout=20)
    if c != 0:
        raise RuntimeError(f'Failed to launch {app_id}: {err or out}')
    res = {'app_id': app_id, 'output': out.strip()}
    _emit(res, args.json, lambda d: print(f"Launched {d['app_id']}"))
    return 0


def cmd_close(client, args):
    _ensure_idle_if_requested(client, args)
    installed, running = _get_installed_and_running(client)
    app_id = tv_parse.resolve_app_id(args.app, installed=installed, running=running)
    c, out, err = client.run(f'app_launcher -t {shlex.quote(app_id)}', timeout=15)
    if c != 0:
        raise RuntimeError(f'Failed to close {app_id}: {err or out}')
    res = {'app_id': app_id, 'output': out.strip()}
    _emit(res, args.json, lambda d: print(f"Closed {d['app_id']}: {d['output']}"))
    return 0


def cmd_close_bg(client, args):
    inspect_script = (
        'enlightenment_info -topvwins 2>/dev/null || true\n'
        'printf "\\n===APPS===\\n"\n'
        'APPS=$(app_launcher -S 2>/dev/null || true)\n'
        'printf "%s\\n" "$APPS"\n'
        'printf "\\n===CMDLINES===\\n"\n'
        'printf "%s\\n" "$APPS" | sed -n "s/.*(\\([0-9][0-9]*\\)).*/\\1/p" | sort -u | while read -r p; do\n'
        '    if [ -r "/proc/$p/cmdline" ]; then\n'
        '        printf "%s\\t" "$p"; tr "\\0" " " < "/proc/$p/cmdline" 2>/dev/null; printf "\\n"\n'
        '    fi\n'
        'done\n'
        'printf "\\n===MEM===\\n"\n'
        'free -m 2>/dev/null || true\n'
    )
    c, out, err = client.run(inspect_script, timeout=15)
    if c != 0:
        raise RuntimeError(f'Failed to inspect running apps: {err or out}')
    p1, rest = out.split('===APPS===', 1)
    if '===CMDLINES===' in rest:
        p2, rest2 = rest.split('===CMDLINES===', 1)
        cmdlines_text, p3 = rest2.split('===MEM===', 1)
    else:
        cmdlines_text = ''
        p2, p3 = rest.split('===MEM===', 1)
    wins = tv_parse.parse_topvwins(p1)
    running = _annotate_preload(tv_parse.parse_running_apps(p2), wins, cmdlines_text)
    mem_before = tv_parse.parse_free_mem(p3)
    pid_map = {a['pid']: a['app_id'] for a in running}
    fg_pid = wins.get('foreground_pid')
    fg_appid = pid_map.get(fg_pid)
    keep_ids = []
    for k in (args.keep or []):
        try:
            keep_ids.append(tv_parse.resolve_app_id(k, running=running))
        except ValueError:
            keep_ids.append(k)
    include_preload = bool(getattr(args, 'include_preload', False))
    targets = tv_parse.select_background_apps(
        running, fg_pid=fg_pid, fg_appid=fg_appid, keep=keep_ids, include_preload=include_preload
    )
    skipped_preload = []
    if not include_preload:
        all_with_preload = tv_parse.select_background_apps(
            running, fg_pid=fg_pid, fg_appid=fg_appid, keep=keep_ids, include_preload=True
        )
        target_ids = {t['app_id'] for t in targets}
        skipped_preload = [t['app_id'] for t in all_with_preload if t['app_id'] not in target_ids]
    closed = []
    if targets and not args.dry_run:
        term_cmd = '\n'.join(f'app_launcher -t {shlex.quote(t["app_id"])} 2>/dev/null || true' for t in targets)
        term_cmd += '\nsleep 0.4\nfree -m 2>/dev/null'
        _, after_out, _ = client.run(term_cmd, timeout=25)
        mem_after = tv_parse.parse_free_mem(after_out)
        closed = [t['app_id'] for t in targets]
    else:
        mem_after = mem_before
    res = {
        'dry_run': args.dry_run,
        'foreground_app': fg_appid,
        'targets': [t['app_id'] for t in targets],
        'closed': closed,
        'skipped_preload': skipped_preload,
        'available_mb_before': mem_before.get('available_mb'),
        'available_mb_after': mem_after.get('available_mb'),
    }
    def show(d):
        preload_note = (
            f"; skipped {len(d['skipped_preload'])} preload app(s): {', '.join(d['skipped_preload'])}"
            if d.get('skipped_preload')
            else ''
        )
        if not d['targets']:
            print(
                f"No background user apps to close (keeping foreground {d['foreground_app']}"
                f"{preload_note}; {d['available_mb_before']} MB available)"
            )
            return
        verb = 'Would close' if d['dry_run'] else 'Closed'
        print(f"{verb} {len(d['targets'])} app(s): {', '.join(d['targets'])}{preload_note}")
        if not d['dry_run']:
            print(f"Available RAM: {d['available_mb_before']} MB -> {d['available_mb_after']} MB")
    _emit(res, args.json, show)
    return 0


def cmd_key(client, args):
    _ensure_idle_if_requested(client, args)
    steps = tv_parse.expand_key_macro(args.keys)
    script = tv_parse.build_key_macro_shell(steps, key_delay=args.delay)
    # Give enough timeout for long macros
    sleep_total = sum(v for k, v in steps if k == 'sleep') + args.delay * len(steps)
    c, out, err = client.run(script, timeout=min(300, max(15, int(sleep_total) + 15)))
    if c != 0:
        raise RuntimeError(f'Key macro failed: {err or out}')
    res = {'steps': len(steps), 'keys': [v for k, v in steps if k == 'key']}
    _emit(res, args.json, lambda d: print(f"Sent {len(d['keys'])} key(s): {' '.join(d['keys'])}"))
    return 0


def cmd_text(client, args):
    _ensure_idle_if_requested(client, args)
    script = tv_parse.build_text_input_shell(
        args.text, submit=args.submit, clear=args.clear, char_delay=args.delay
    )
    est = len(args.text) * (args.delay + 0.04) + args.clear * 0.05
    c, out, err = client.run(script, timeout=min(300, max(15, int(est) + 15)))
    if c != 0:
        raise RuntimeError(f'Text input failed: {err or out}')
    res = {'length': len(args.text), 'submitted': bool(args.submit), 'cleared': args.clear}
    _emit(res, args.json, lambda d: print(f"Typed {d['length']} character(s)" + (' + Return' if d['submitted'] else '')))
    return 0


def cmd_playback(client, args, action):
    _ensure_idle_if_requested(client, args)
    key_map = {
        'play': 'XF86AudioPlay',
        'pause': 'XF86AudioPause',
        'play-pause': 'XF86AudioPlay',
        'stop': 'XF86AudioStop',
        'next': 'XF86AudioNext',
        'prev': 'XF86PreviousChapter',
        'rewind': 'XF86AudioRewind',
        'ff': 'XF86NextChapter',
    }
    sym = key_map[action]
    script = tv_parse.build_key_macro_shell([('key', sym)], key_delay=0)
    c, out, err = client.run(script, timeout=15)
    if c != 0:
        raise RuntimeError(f'Playback action {action} failed: {err or out}')
    res = {'action': action, 'key': sym}
    _emit(res, args.json, lambda d: print(f"Sent {d['action']} ({d['key']})"))
    return 0


def cmd_volume(client, args):
    current = tv_http.get_volume(client.host, timeout=2.0)
    if args.value is None or args.value == 'get':
        res = {'volume': current, 'mute': tv_http.get_mute(client.host, timeout=2.0)}
        _emit(res, args.json, lambda d: print(f"Volume: {d['volume']} ({'muted' if d['mute'] else 'unmuted'})"))
        return 0
    _ensure_idle_if_requested(client, args)
    raw = str(args.value).strip()
    if raw.startswith(('+', '-')):
        delta = int(raw)
        if current is None:
            # No UPnP readout: just send key steps directly
            sym = 'XF86AudioRaiseVolume' if delta >= 0 else 'XF86AudioLowerVolume'
            steps = [('key', sym)] * min(abs(delta), 50)
            if steps:
                client.run(tv_parse.build_key_macro_shell(steps, key_delay=0.12), timeout=25)
            res = {'delta': delta, 'volume': tv_http.get_volume(client.host, timeout=2.0)}
            _emit(res, args.json, lambda d: print(f"Volume adjusted by {d['delta']:+d} -> {d['volume']}"))
            return 0
        target = max(0, min(100, current + delta))
    else:
        target = max(0, min(100, int(raw)))

    # Try fast UPnP SetVolume first, polling briefly for TV state propagation
    # (~100 ms on Tizen OLEDs) before falling back to key presses.
    method = 'noop'
    if current != target:
        try:
            tv_http.set_volume_upnp(client.host, target, timeout=2.0)
            check = None
            for _ in range(3):
                time.sleep(0.15)
                check = tv_http.get_volume(client.host, timeout=2.0)
                if check == target or (check is not None and current is not None and check != current):
                    break
            if check == target or (check is not None and current is not None and check != current):
                method = 'upnp'
                final_vol = check
            else:
                raise RuntimeError('UPnP SetVolume ignored by TV')
        except Exception:
            if current is None:
                raise RuntimeError('Cannot compute key steps without current volume')
            diff = target - current
            sym = 'XF86AudioRaiseVolume' if diff > 0 else 'XF86AudioLowerVolume'
            steps = [('key', sym)] * abs(diff)
            if steps:
                script = tv_parse.build_key_macro_shell(steps, key_delay=0.12)
                c, out, err = client.run(script, timeout=max(20, int(len(steps) * 0.25) + 15))
                if c != 0:
                    raise RuntimeError(f'Volume key adjustment failed: {err or out}')
            time.sleep(0.2)
            final_vol = tv_http.get_volume(client.host, timeout=2.0)
            method = 'keys'
    else:
        final_vol = current

    res = {'before': current, 'target': target, 'volume': final_vol, 'method': method}
    _emit(res, args.json, lambda d: print(f"Volume: {d['before']} -> {d['volume']} ({d['method']})"))
    return 0


def cmd_mute(client, args):
    current = tv_http.get_mute(client.host, timeout=2.0)
    action = (args.state or 'get').lower()
    if action == 'get':
        res = {'mute': current}
        _emit(res, args.json, lambda d: print('Muted' if d['mute'] else 'Unmuted'))
        return 0
    _ensure_idle_if_requested(client, args)
    desired = {'on': True, 'true': True, '1': True, 'off': False, 'false': False, '0': False}.get(action)
    if action != 'toggle' and desired is None:
        raise ValueError(f'Invalid mute action {action!r}; use get, on, off, or toggle')
    method = 'noop'
    after = current
    if action == 'toggle' or current is None or current != desired:
        # Prefer XF86AudioMute over UPnP SetMute: on Tizen OLEDs SetMute is
        # ignored by hardware audio and can interfere with the next mute key.
        script = tv_parse.build_key_macro_shell([('key', 'XF86AudioMute')], key_delay=0)
        try:
            for attempt in range(2):
                c, out, err = client.run(script, timeout=15)
                if c != 0:
                    raise RuntimeError(f'Mute toggle failed: {err or out}')
                method = 'key'
                for _ in range(6):
                    time.sleep(0.12)
                    after = tv_http.get_mute(client.host, timeout=2.0)
                    if (desired is not None and after == desired) or (current is not None and after != current):
                        break
                if current is None or after != current or (desired is not None and after == desired):
                    break
                if attempt == 0:
                    time.sleep(0.3)
        except (SDBError, OSError, TimeoutError, RuntimeError):
            if desired is None:
                raise
            tv_http.set_mute_upnp(client.host, desired, timeout=2.0)
            time.sleep(0.2)
            after = tv_http.get_mute(client.host, timeout=2.0)
            method = 'upnp'
    res = {'before': current, 'mute': after, 'method': method}
    _emit(res, args.json, lambda d: print(f"Mute: {d['before']} -> {d['mute']} ({d['method']})"))
    return 0


def cmd_power(client, args):
    action = (args.action or 'status').lower()
    info = tv_http.get_device_info(client.host, timeout=2.0)
    power = str((info or {}).get('device', {}).get('PowerState') or '').lower() or ('off' if info is None else 'unknown')
    if action == 'status':
        res = {'power': power, 'wifi_mac': (info or {}).get('device', {}).get('wifiMac')}
        _emit(res, args.json, lambda d: print(f"Power: {d['power']}"))
        return 0

    if action == 'on':
        if power == 'on':
            res = {'power': 'on', 'action': 'noop'}
            _emit(res, args.json, lambda d: print('TV is already on'))
            return 0
        wol_sent = False

        def _poll_until_on(max_seconds):
            nonlocal power
            deadline = time.monotonic() + max_seconds
            while time.monotonic() < deadline:
                info2 = tv_http.get_device_info(client.host, timeout=1.5)
                if info2 is not None:
                    st = str(info2.get('device', {}).get('PowerState') or '').lower()
                    if st:
                        power = st
                elif power == 'standby':
                    power = 'off'
                if power == 'on':
                    return True
                time.sleep(0.5)
            return power == 'on'

        def _send_wol_and_wait():
            nonlocal wol_sent
            mac = tv_config.resolve_mac(args.mac)
            if not mac:
                return False
            tv_http.send_wol(mac, host=client.host, broadcast=args.broadcast)
            wol_sent = True
            tv_http.wait_for_tcp(client.host, 8001, timeout=args.wait)
            # On Tizen OLEDs, REST :8001 transiently reports PowerState=standby
            # for ~2-3s after WoL before transitioning to PowerState=on on its own.
            # Wait for that transition before sending XF86PowerOff (which would
            # otherwise toggle the TV right back into standby).
            _poll_until_on(min(args.wait, 8.0))
            return True

        if power == 'off':
            if not _send_wol_and_wait():
                raise ValueError('TV is off; provide --mac, TV_MAC, or tv_mac in config.json for Wake-on-LAN')
        if power != 'on':
            # Wake from standby via SDB power key; fall back to WoL if SDB is
            # unreachable or the TV dropped into deep standby mid-transition.
            script = tv_parse.build_key_macro_shell([('key', 'XF86PowerOff')], key_delay=0)
            try:
                client.run(script, timeout=15)
                _poll_until_on(min(args.wait, 6.0))
            except (SDBError, OSError, TimeoutError, RuntimeError):
                if wol_sent or not _send_wol_and_wait():
                    raise
            if power != 'on' and not wol_sent:
                _send_wol_and_wait()
        res = {'power': power, 'wol_sent': wol_sent}
        _emit(res, args.json, lambda d: print(f"Power: {d['power']} (wol={d['wol_sent']})"))
        return 0

    if action in ('off', 'standby', 'toggle'):
        _ensure_idle_if_requested(client, args)
        if action in ('off', 'standby') and power in ('off', 'standby'):
            res = {'power': power, 'action': 'noop'}
            _emit(res, args.json, lambda d: print(f"TV is already {d['power']}"))
            return 0
        script = tv_parse.build_key_macro_shell([('key', 'XF86PowerOff')], key_delay=0)
        c, out, err = client.run(script, timeout=15)
        if c != 0:
            raise RuntimeError(f'Power toggle failed: {err or out}')
        after = power
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            time.sleep(0.4)
            info2 = tv_http.get_device_info(client.host, timeout=1.5)
            after = str((info2 or {}).get('device', {}).get('PowerState') or '').lower() or ('off' if info2 is None else 'standby')
            if after != power:
                break
        res = {'before': power, 'power': after}
        _emit(res, args.json, lambda d: print(f"Power: {d['before']} -> {d['power']}"))
        return 0

    raise ValueError(f'Unknown power action {action!r}')


def cmd_input(client, args):
    target = (args.target or 'status').lower()
    def read_source():
        c, out, _ = client.run(
            'buxton2ctl get system db/emp/mainsource 2>/dev/null; printf "\\n===ACT===\\n"; buxton2ctl get system db/device-detector-service/source-activity 2>/dev/null',
            timeout=15,
        )
        if c != 0:
            return {'code': None, 'name': 'unknown', 'devices': []}
        p1, p2 = (out.split('===ACT===', 1) + [''])[:2]
        return tv_parse.parse_source_info(p1, p2)

    if target == 'status':
        src = read_source()
        def show(d):
            print(f"Input: {d['name']} (code={d['code']})")
            for dev in d['devices']:
                print(f"  Port {dev['port']}: {dev['name']} (type={dev['dev_type']})")
        _emit(src, args.json, show)
        return 0

    _ensure_idle_if_requested(client, args)
    if target in ('tv', 'livetv'):
        client.run(tv_parse.build_key_macro_shell([('key', 'XF86TV')], key_delay=0), timeout=15)
    elif target in ('source', 'picker'):
        client.run('app_launcher -s com.samsung.tv.coba.source', timeout=15)
    elif target in ('hdmi', 'next'):
        client.run(tv_parse.build_key_macro_shell([('key', 'XF86Hdmi')], key_delay=0), timeout=15)
    elif target in ('hdmi1', 'hdmi2', 'hdmi3', 'hdmi4'):
        for _ in range(5):
            cur = read_source()
            if cur['name'] == target:
                break
            client.run(tv_parse.build_key_macro_shell([('key', 'XF86Hdmi')], key_delay=0), timeout=15)
            time.sleep(0.8)
    else:
        raise ValueError(f'Unsupported input target {target!r}; use status, tv, hdmi, hdmi1..4, or source')

    after = read_source()
    res = {'target': target, 'source': after}
    _emit(res, args.json, lambda d: print(f"Input switched -> {d['source']['name']} (code={d['source']['code']})"))
    return 0


def cmd_youtube(client, args):
    _ensure_idle_if_requested(client, args)
    mode = 'auto'
    target_parts = list(args.target)
    if args.search:
        mode = 'search'
    elif args.playlist:
        mode = 'playlist'
    elif args.url:
        mode = 'url'
    elif len(target_parts) >= 2 and target_parts[0].lower() in ('search', 'playlist', 'watch', 'url'):
        sub = target_parts.pop(0).lower()
        mode = 'auto' if sub == 'watch' else sub
    target = ' '.join(target_parts).strip()
    url = tv_parse.build_youtube_url(target, mode=mode)
    shell_cmd = tv_parse.build_youtube_launch_shell(url)
    c, out, err = client.run(shell_cmd, timeout=20)
    if c != 0:
        raise RuntimeError(f'YouTube deep-link launch failed: {err or out}')
    res = {'url': url, 'mode': mode, 'output': out.strip()}
    _emit(res, args.json, lambda d: print(f"YouTube opened ({d['mode']}): {d['url']}"))
    return 0


def cmd_shot(client, args):
    res = capture_screenshot(client, out_path=args.out, full=args.full, ocr=args.ocr)
    def show(d):
        for warn in (d.get('warnings') or ([d['warning']] if d.get('warning') else [])):
            print(f"tv shot: warning: {warn}", file=sys.stderr)
        print(d['path'])
        if d.get('ocr'):
            print(d['ocr'])
    _emit(res, args.json, show)
    return 0


def _build_jellyfin_client(args):
    base_url = tv_config.resolve_jellyfin_url(getattr(args, 'jellyfin_url', None))
    if not base_url:
        raise ValueError('Specify Jellyfin URL via --jellyfin-url, JELLYFIN_URL, or config.json jellyfin_url')
    api_key = getattr(args, 'api_key', None) or os.environ.get('JELLYFIN_API_KEY')
    jf = tv_jellyfin.JellyfinClient(base_url, token=api_key)
    if not api_key:
        user = tv_config.resolve_jellyfin_user(getattr(args, 'user', None))
        pw = None
        if getattr(args, 'password_fd', None) is not None:
            pw = tv_jellyfin.read_secret_from_fd(args.password_fd)
        elif getattr(args, 'password_stdin', False):
            pw = sys.stdin.readline().rstrip('\r\n')
        elif os.environ.get('JELLYFIN_PASSWORD'):
            pw = os.environ['JELLYFIN_PASSWORD']
        if not user or not pw:
            raise ValueError(
                'Provide JELLYFIN_API_KEY/--api-key, or --user with --password-fd/--password-stdin/JELLYFIN_PASSWORD'
            )
        jf.authenticate_by_name(user, pw)
    return jf


def _progress(args, message):
    """Emit concise progress to stderr only in human mode (never pollutes --json)."""
    if not getattr(args, 'json', False):
        print(f'tv: {message}', file=sys.stderr, flush=True)


def _resolve_moonfin_session(client, jf, args, auto_launch=False):
    hint = getattr(args, 'device', None) or tv_config.load_config().get('moonfin_device_name')
    session = jf.find_moonfin_session(device_hint=hint)
    if session:
        if auto_launch:
            # Ensure Moonfin is brought to the foreground even if its Jellyfin
            # WebSocket session was already alive in the background.
            try:
                client.run('app_launcher -s MoonfinApp.moonfin', timeout=15)
            except (SDBError, OSError, TimeoutError, RuntimeError):
                pass
        return session
    if not auto_launch:
        return None
    _progress(args, 'launching Moonfin and waiting for Jellyfin session...')
    client.run('app_launcher -s MoonfinApp.moonfin', timeout=20)
    deadline = time.monotonic() + getattr(args, 'wait', 20.0)
    while time.monotonic() < deadline:
        time.sleep(0.5)
        session = jf.find_moonfin_session(device_hint=hint)
        if session:
            return session
    return None


def cmd_moonfin(client, args):
    jf = _build_jellyfin_client(args)
    sub = args.moonfin_cmd

    if sub == 'sessions':
        sessions = jf.list_sessions()
        summary = [
            {
                'id': s.get('Id'),
                'client': s.get('Client'),
                'device': s.get('DeviceName'),
                'user': s.get('UserName'),
                'remote_control': bool(s.get('SupportsRemoteControl')),
                'now_playing': (s.get('NowPlayingItem') or {}).get('Name'),
                'paused': (s.get('PlayState') or {}).get('IsPaused'),
            }
            for s in sessions
        ]
        def show(rows):
            for r in rows:
                np = f" playing={r['now_playing']}" if r['now_playing'] else ''
                rc = 'rc=yes' if r['remote_control'] else 'rc=no'
                print(f"{r['id']}  {r['client']} / {r['device']} ({rc}){np}")
        _emit(summary, args.json, show)
        return 0

    if sub == 'search':
        types = [args.type.capitalize()] if args.type else ['Movie', 'Series', 'Episode']
        items = jf.search_items(' '.join(args.query), item_types=types, limit=args.limit)
        summary = [
            {
                'id': i.get('Id'),
                'type': i.get('Type'),
                'name': i.get('Name'),
                'year': i.get('ProductionYear'),
                'series': i.get('SeriesName'),
            }
            for i in items
        ]
        _emit(summary, args.json, lambda rows: [
            print(f"{r['id']}  [{r['type']}] {r['name']}" + (f" ({r['year']})" if r['year'] else ''))
            for r in rows
        ])
        return 0

    if sub == 'status':
        session = _resolve_moonfin_session(client, jf, args, auto_launch=False)
        if not session:
            raise RuntimeError('No active Moonfin session found on Jellyfin')
        ps = session.get('PlayState') or {}
        np = session.get('NowPlayingItem') or {}
        res = {
            'session_id': session.get('Id'),
            'client': session.get('Client'),
            'device': session.get('DeviceName'),
            'now_playing': np.get('Name'),
            'series': np.get('SeriesName'),
            'item_id': np.get('Id'),
            'paused': ps.get('IsPaused'),
            'position_sec': round(tv_jellyfin.ticks_to_seconds(ps['PositionTicks']), 1) if ps.get('PositionTicks') is not None else None,
        }
        _emit(res, args.json, lambda d: print(
            f"Moonfin ({d['device']}): {d['now_playing']}"
            f" ({'paused' if d['paused'] else 'playing'} @ {d['position_sec']}s)"
            if d['now_playing']
            else f"Moonfin ({d['device']}): idle"
        ))
        return 0

    if sub == 'play':
        _ensure_idle_if_requested(client, args)
        query = ' '.join(args.query)
        item = jf.resolve_playable_item(query, season=args.season, episode=args.episode, item_type=args.type)
        session = _resolve_moonfin_session(client, jf, args, auto_launch=not args.no_launch)
        if not session:
            raise RuntimeError('No remote-controllable Moonfin session found on Jellyfin (is Moonfin open and signed in?)')
        start_ticks = None
        if args.start is not None:
            mode, secs = tv_jellyfin.parse_timestamp(args.start)
            if mode != 'absolute':
                raise ValueError('--start must be an absolute timestamp (e.g. 90 or 1:30)')
            start_ticks = tv_jellyfin.seconds_to_ticks(secs)
        jf.play_items(
            session['Id'],
            [item['Id']],
            play_command='PlayNow',
            start_ticks=start_ticks,
            audio_index=args.audio,
            subtitle_index=args.sub,
        )
        paused = False
        if args.pause:
            _progress(args, 'waiting for playback to start before pausing...')
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                time.sleep(0.5)
                cur = jf.find_moonfin_session(device_hint=session['Id'])
                if cur and (cur.get('NowPlayingItem') or {}).get('Id') == item['Id']:
                    jf.send_playstate(session['Id'], 'Pause')
                    paused = True
                    break
            if not paused:
                jf.send_playstate(session['Id'], 'Pause')
                paused = True
        res = {
            'session_id': session['Id'],
            'item_id': item['Id'],
            'name': item.get('Name'),
            'series': item.get('SeriesName'),
            'season': item.get('ParentIndexNumber'),
            'episode': item.get('IndexNumber'),
            'paused': paused,
        }
        _emit(res, args.json, lambda d: print(
            f"Moonfin playing: {d.get('series') + ' - ' if d.get('series') else ''}{d['name']}"
            + (' (paused)' if d['paused'] else '')
        ))
        return 0

    if sub in ('pause', 'resume', 'stop', 'next', 'prev'):
        _ensure_idle_if_requested(client, args)
        session = _resolve_moonfin_session(client, jf, args, auto_launch=False)
        if not session:
            raise RuntimeError('No active Moonfin session found on Jellyfin')
        cmd_map = {'pause': 'Pause', 'resume': 'Unpause', 'stop': 'Stop', 'next': 'NextTrack', 'prev': 'PreviousTrack'}
        jf.send_playstate(session['Id'], cmd_map[sub])
        res = {'session_id': session['Id'], 'command': cmd_map[sub]}
        _emit(res, args.json, lambda d: print(f"Moonfin {d['command']} sent"))
        return 0

    if sub == 'seek':
        _ensure_idle_if_requested(client, args)
        session = _resolve_moonfin_session(client, jf, args, auto_launch=False)
        if not session:
            raise RuntimeError('No active Moonfin session found on Jellyfin')
        mode, secs = tv_jellyfin.parse_timestamp(args.position)
        if mode == 'relative':
            cur_ticks = (session.get('PlayState') or {}).get('PositionTicks') or 0
            target_sec = max(0.0, tv_jellyfin.ticks_to_seconds(cur_ticks) + secs)
        else:
            target_sec = max(0.0, secs)
        ticks = tv_jellyfin.seconds_to_ticks(target_sec)
        jf.send_playstate(session['Id'], 'Seek', seek_ticks=ticks)
        res = {'session_id': session['Id'], 'position_sec': round(target_sec, 1), 'ticks': ticks}
        _emit(res, args.json, lambda d: print(f"Moonfin seeked to {d['position_sec']}s"))
        return 0

    if sub == 'message':
        session = _resolve_moonfin_session(client, jf, args, auto_launch=False)
        if not session:
            raise RuntimeError('No active Moonfin session found on Jellyfin')
        jf.send_general_command(session['Id'], 'DisplayMessage', {'Header': args.header or 'TV', 'Text': ' '.join(args.text)})
        res = {'session_id': session['Id'], 'sent': True}
        _emit(res, args.json, lambda d: print('Moonfin message displayed'))
        return 0

    raise ValueError(f'Unknown moonfin subcommand: {sub}')


def cmd_seek(client, args):
    _ensure_idle_if_requested(client, args)
    mode, secs = tv_jellyfin.parse_timestamp(args.position)
    if args.via == 'jellyfin':
        args.moonfin_cmd = 'seek'
        return cmd_moonfin(client, args)
    # Key-based relative seek (typical 10s step per Left/Right press)
    if mode != 'relative':
        raise ValueError('Absolute seek requires `--via jellyfin` (or `tv moonfin seek`); key seek expects +N or -N seconds')
    steps_n = max(1, min(30, int(round(abs(secs) / float(args.step_sec)))))
    sym = 'Right' if secs >= 0 else 'Left'
    script = tv_parse.build_key_macro_shell([('key', sym)] * steps_n, key_delay=0.18)
    c, out, err = client.run(script, timeout=25)
    if c != 0:
        raise RuntimeError(f'Seek key sequence failed: {err or out}')
    res = {'delta_sec': secs, 'key': sym, 'steps': steps_n}
    _emit(res, args.json, lambda d: print(f"Seeked {d['delta_sec']:+.0f}s ({d['key']}*{d['steps']})"))
    return 0


def cmd_update_moonfin(client, args):
    if args.check:
        res = tv_moonfin.check_update(client.run, repo=args.repo, tag=args.version)
        def show(d):
            inst = d['installed'].get('version') or 'not installed'
            lat = d['latest']['version']
            status = 'UPDATE AVAILABLE' if d['update_available'] else 'up to date'
            print(f"Moonfin: installed={inst}, latest={lat} ({status})")
            print(f"Asset:   {d['latest']['asset_name']} ({d['latest'].get('asset_size')} bytes)")
        _emit(res, args.json, show)
        return 0

    _ensure_idle_if_requested(client, args)
    signing = tv_config.resolve_signing_config(
        cert_dir=args.cert_dir,
        author_p12=args.author_p12,
        distributor_p12=args.distributor_p12,
        password_file=args.password_file,
    )
    pw = None
    if args.password_fd is not None:
        pw = tv_jellyfin.read_secret_from_fd(args.password_fd)
    elif args.password_stdin:
        pw = sys.stdin.readline().rstrip('\r\n')
    elif os.environ.get('TV_SIGN_PASSWORD'):
        pw = os.environ['TV_SIGN_PASSWORD']
    elif signing['password_file'] and signing['password_file'].is_file():
        pw = signing['password_file'].read_text().strip()
    if not pw:
        raise ValueError(
            'Provide signing password via --password-fd, --password-stdin, TV_SIGN_PASSWORD, or --password-file'
        )
    res = tv_moonfin.perform_upgrade(
        run_fn=client.run,
        pull_fn=client.pull,
        push_fn=client.push,
        author_p12=signing['author_p12'],
        distributor_p12=signing['distributor_p12'],
        author_password=pw,
        repo=args.repo,
        tag=args.version,
        wgt_file=args.wgt,
        backup_dir=args.backup_dir,
        force=args.force,
        skip_backup=args.skip_backup,
    )
    def show(d):
        if not d.get('upgraded'):
            print(f"Moonfin already up to date ({d.get('before_version')})")
            return
        print(f"Moonfin upgraded: {d['before_version']} -> {d['after_version']}")
        if d.get('backup_path'):
            print(f"Backup: {d['backup_path']}")
        print(f"Login/settings preserved (Local Storage leveldb): {d['leveldb_preserved']}")
    _emit(res, args.json, show)
    return 0


def cmd_session(client, args):
    sub = args.session_cmd or 'status'
    if sub == 'status':
        info = tv_session.status(client.host)
    elif sub == 'start':
        info = tv_session.start(client.host, idle=args.idle)
    elif sub == 'stop':
        stopped = tv_session.stop(client.host)
        info = {'stopped': bool(stopped)}
    else:
        raise ValueError(f'Unknown session action {sub!r}')
    _emit(info, args.json, lambda d: print(json.dumps(d), flush=True))
    return 0


def cmd_exec(client, args):
    code, out, err = client.run(args.command, timeout=args.timeout)
    if args.json:
        print(json.dumps({'exit_code': code, 'stdout': out, 'stderr': err}, indent=2))
    else:
        if out:
            sys.stdout.write(out)
        if err:
            sys.stderr.write(err)
    return code


def cmd_config(args):
    if args.config_cmd == 'show' or args.config_cmd is None:
        cfg = tv_config.load_config()
        data = {'path': str(tv_config.config_path()), 'config': cfg}
        _emit(data, args.json, lambda d: print(f"{d['path']}:\n{json.dumps(d['config'], indent=2)}"))
        return 0
    updates = {}
    if args.set_tv is not None:
        updates['tv_host'] = tv_config.resolve_host(args.set_tv)
    if args.set_mac is not None:
        updates['tv_mac'] = tv_config.normalize_mac(args.set_mac)
    if args.set_jellyfin_url is not None:
        updates['jellyfin_url'] = tv_config.resolve_jellyfin_url(args.set_jellyfin_url)
    if args.set_jellyfin_user is not None:
        updates['jellyfin_user'] = tv_config.resolve_jellyfin_user(args.set_jellyfin_user)
    if args.set_cert_dir is not None:
        updates['sign_cert_dir'] = str(Path(args.set_cert_dir).expanduser())
    path = tv_config.save_config(updates)
    res = {'path': str(path), 'updated': sorted(updates.keys())}
    _emit(res, args.json, lambda d: print(f"Updated {d['path']}: {', '.join(d['updated']) or 'no changes'}"))
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog='tv',
        description='Fast Samsung Tizen TV remote control, deep links, status, and Moonfin updater.',
    )
    p.add_argument('--tv', help='TV IP/hostname (overrides TV_HOST and config.json)')
    p.add_argument('--json', action='store_true', help='emit machine-readable JSON')
    p.add_argument('--no-session', action='store_true', help='use one-shot tv-access instead of persistent SdbSession')
    p.add_argument('--timeout', type=int, default=45, help='command timeout in seconds (1–300)')
    p.add_argument('--if-idle', action='store_true', help='refuse visible/mutating actions if media is currently playing')

    sub = p.add_subparsers(dest='cmd', required=True)

    sp = sub.add_parser('status', help='power, foreground app, volume/mute, input, playback, RAM')
    sp.add_argument('--shot', nargs='?', const='__auto__', help='also capture compositor screenshot (optional path)')
    sp.add_argument('--ocr', action='store_true', help='capture screenshot and include tesseract OCR summary')

    sp = sub.add_parser('apps', help='list installed or running TV apps')
    sp.add_argument('--running', action='store_true', help='list running apps only')
    sp.add_argument('--all', action='store_true', help='include system/background services')

    sp = sub.add_parser('launch', help='launch an app by friendly name or Tizen appId')
    sp.add_argument('app', help='e.g. youtube, moonfin, netflix, prime, spotify, browser, or appId')

    sp = sub.add_parser('close', help='terminate an app by friendly name or appId')
    sp.add_argument('app', help='app name or appId')

    sp = sub.add_parser('close-bg', help='close background user apps to free RAM (keeps foreground, system & preload)')
    sp.add_argument('--dry-run', action='store_true', help='show which apps would be closed without closing')
    sp.add_argument('--keep', action='append', default=[], help='additional app name/ID to keep running')
    sp.add_argument('--include-preload', action='store_true', help='also terminate warm-preload / recovery pool apps (may respawn)')

    sp = sub.add_parser('youtube', aliases=['yt'], help='open YouTube video, search, or playlist via Cobalt deep link')
    sp.add_argument('target', nargs='+', help='video ID/URL, playlist ID, or `search <query>` / `playlist <id>`')
    sp.add_argument('--search', action='store_true', help='treat target as YouTube search query')
    sp.add_argument('--playlist', action='store_true', help='treat target as playlist ID or URL')
    sp.add_argument('--url', action='store_true', help='pass URL verbatim to Cobalt')

    for name, help_txt in [
        ('play', 'send Play media key'),
        ('pause', 'send Pause media key'),
        ('play-pause', 'toggle play/pause'),
        ('stop', 'send Stop media key'),
        ('next', 'next track/video'),
        ('prev', 'previous track/chapter'),
        ('rewind', 'rewind playback'),
        ('ff', 'fast-forward playback'),
    ]:
        sub.add_parser(name, help=help_txt)

    sp = sub.add_parser('seek', help='seek playback (+30, -15, or absolute with --via jellyfin)')
    sp.add_argument('position', help='e.g. +30, -15, 90, 1:30')
    sp.add_argument('--via', choices=['keys', 'jellyfin'], default='keys')
    sp.add_argument('--step-sec', type=float, default=10.0, help='seconds per Left/Right key step')
    sp.add_argument('--jellyfin-url', help='Jellyfin base URL (for --via jellyfin)')
    sp.add_argument('--api-key', help='Jellyfin API key')
    sp.add_argument('--user', help='Jellyfin username')
    sp.add_argument('--password-fd', type=int)
    sp.add_argument('--password-stdin', action='store_true')
    sp.add_argument('--device', help='Moonfin device name hint')

    sp = sub.add_parser('volume', aliases=['vol'], help='get or set volume (0-100, +N, -N)')
    sp.add_argument('value', nargs='?', help='get, 0-100, +N, or -N')

    sp = sub.add_parser('mute', help='get or set mute (get|on|off|toggle)')
    sp.add_argument('state', nargs='?', default='get', help='get, on, off, or toggle')

    sp = sub.add_parser('power', help='get power state, wake via WoL, or standby')
    sp.add_argument('action', nargs='?', default='status', choices=['status', 'on', 'off', 'standby', 'toggle'])
    sp.add_argument('--mac', help='TV MAC address for Wake-on-LAN')
    sp.add_argument('--broadcast', help='optional directed broadcast IPv4 address')
    sp.add_argument('--wait', type=float, default=15.0, help='seconds to wait for TV to come online')

    sub.add_parser('standby', help='put the TV into standby (alias for `power off`)')

    sp = sub.add_parser('input', help='get or switch input source (status|tv|hdmi|hdmi1..4|source)')
    sp.add_argument('target', nargs='?', default='status')

    sp = sub.add_parser('key', help='send key macro (aliases, repeats like Down*3, sleep:0.5)')
    sp.add_argument('keys', nargs='+')
    sp.add_argument('--delay', type=float, default=0.25, help='delay between keys in seconds (default 0.25)')

    sp = sub.add_parser('text', help='type ASCII text into the focused TV search/input field')
    sp.add_argument('text', help='ASCII text to type')
    sp.add_argument('--submit', action='store_true', help='press Return after typing')
    sp.add_argument('--clear', type=int, default=0, help='send N BackSpaces before typing')
    sp.add_argument('--delay', type=float, default=0.05, help='delay between characters in seconds')

    sp = sub.add_parser('shot', help='fast compositor screenshot via persistent session pull')
    sp.add_argument('out', nargs='?', help='output PNG path')
    sp.add_argument('--full', action='store_true', help='skip default 960px resize')
    sp.add_argument('--ocr', action='store_true', help='also run tesseract OCR on the capture')

    # Moonfin Jellyfin Sessions remote control
    mp = sub.add_parser('moonfin', help='control Moonfin via Jellyfin Sessions API (play, search, seek, pause)')
    mp.add_argument('--jellyfin-url', help='Jellyfin server URL (or JELLYFIN_URL / config.json)')
    mp.add_argument('--api-key', help='Jellyfin API key (or JELLYFIN_API_KEY)')
    mp.add_argument('--user', help='Jellyfin username (or JELLYFIN_USER / config.json)')
    mp.add_argument('--password-fd', type=int, help='read Jellyfin password from open file descriptor')
    mp.add_argument('--password-stdin', action='store_true', help='read Jellyfin password from stdin')
    mp.add_argument('--device', help='optional Moonfin device/session hint')
    mp.add_argument('--wait', type=float, default=20.0, help='seconds to wait for Moonfin session after launch')
    msub = mp.add_subparsers(dest='moonfin_cmd', required=True)
    msub.add_parser('sessions', help='list active Jellyfin sessions')
    msub.add_parser('status', help='show active Moonfin playback session')
    ms = msub.add_parser('search', help='search Jellyfin library')
    ms.add_argument('query', nargs='+')
    ms.add_argument('--type', choices=['movie', 'series', 'episode'])
    ms.add_argument('--limit', type=int, default=10)
    mpl = msub.add_parser('play', help='play a movie, series episode, or Jellyfin ItemId on Moonfin')
    mpl.add_argument('query', nargs='+', help='title or 32-hex Jellyfin ItemId')
    mpl.add_argument('--season', type=int, help='season number (for series)')
    mpl.add_argument('--episode', type=int, help='episode number (for series)')
    mpl.add_argument('--type', choices=['movie', 'series', 'episode'])
    mpl.add_argument('--start', help='start timestamp (seconds or MM:SS / HH:MM:SS)')
    mpl.add_argument('--pause', action='store_true', help='pause immediately once playback starts')
    mpl.add_argument('--audio', type=int, help='audio stream index')
    mpl.add_argument('--sub', type=int, help='subtitle stream index (-1 to disable)')
    mpl.add_argument('--no-launch', action='store_true', help='do not auto-launch Moonfin if no session is active')
    for mact in ('pause', 'resume', 'stop', 'next', 'prev'):
        msub.add_parser(mact, help=f'send {mact} to Moonfin session')
    msk = msub.add_parser('seek', help='seek Moonfin playback (90, 1:30, +30, -15)')
    msk.add_argument('position')
    mmsg = msub.add_parser('message', help='show a toast message inside Moonfin')
    mmsg.add_argument('text', nargs='+')
    mmsg.add_argument('--header', default='TV')

    # Moonfin updater
    up = sub.add_parser('update-moonfin', help='check or safely update Moonfin in-place (keeps login/settings)')
    up.add_argument('--check', action='store_true', help='only compare installed vs latest GitHub release')
    up.add_argument('--version', help='specific release tag (default: latest)')
    up.add_argument('--repo', default=tv_moonfin.DEFAULT_MOONFIN_REPO, help='GitHub repo (default: Moonfin-Client/Smart-TV)')
    up.add_argument('--wgt', help='use a local .wgt file instead of downloading from GitHub')
    up.add_argument('--cert-dir', help='directory containing author.p12, distributor.p12, optional password.txt')
    up.add_argument('--author-p12', help='path to author.p12')
    up.add_argument('--distributor-p12', help='path to distributor.p12')
    up.add_argument('--password-file', help='path to certificate password file')
    up.add_argument('--password-fd', type=int, help='read certificate password from open file descriptor')
    up.add_argument('--password-stdin', action='store_true', help='read certificate password from stdin')
    up.add_argument('--backup-dir', help='local directory for pre-upgrade tar.gz backup')
    up.add_argument('--skip-backup', action='store_true', help='skip local backup before upgrade')
    up.add_argument('--force', action='store_true', help='reinstall even if same version or Moonfin in foreground')

    # Session management
    sp = sub.add_parser('session', help='manage persistent loopback SDB root session')
    sp.add_argument('session_cmd', nargs='?', default='status', choices=['status', 'start', 'stop'])
    sp.add_argument('--idle', type=int, default=tv_session.DEFAULT_IDLE_SECONDS, help='idle timeout in seconds (10-86400)')

    # Raw fast shell command
    sp = sub.add_parser('exec', help='run a root shell command via persistent session')
    sp.add_argument('command')

    # Local config
    cp = sub.add_parser('config', help='inspect or update local ~/.config/tv-access/config.json')
    csub = cp.add_subparsers(dest='config_cmd')
    csub.add_parser('show', help='show local config')
    cs = csub.add_parser('set', help='update local config values (never stores passwords)')
    cs.add_argument('--tv', dest='set_tv')
    cs.add_argument('--mac', dest='set_mac')
    cs.add_argument('--jellyfin-url', dest='set_jellyfin_url')
    cs.add_argument('--jellyfin-user', dest='set_jellyfin_user')
    cs.add_argument('--cert-dir', dest='set_cert_dir')

    return p


def _hoist_flags(tokens, bool_flags, value_flags, stop_at_cmds=()):
    """Move recognized shared flags ahead of subcommands while preserving `--` and command args."""
    hoisted = []
    rest = []
    i = 0
    n = len(tokens)
    seen_cmd = None
    while i < n:
        tok = tokens[i]
        if tok == '--':
            rest.extend(tokens[i:])
            break
        if seen_cmd in stop_at_cmds:
            rest.extend(tokens[i:])
            break
        if tok in bool_flags:
            hoisted.append(tok)
            i += 1
            continue
        matched_val = False
        for flag in value_flags:
            if tok == flag and i + 1 < n:
                hoisted.extend([tok, tokens[i + 1]])
                i += 2
                matched_val = True
                break
            if tok.startswith(flag + '='):
                hoisted.append(tok)
                i += 1
                matched_val = True
                break
        if matched_val:
            continue
        if seen_cmd is None and not tok.startswith('-'):
            seen_cmd = tok
        rest.append(tok)
        i += 1
    return hoisted + rest


def _normalize_argv(argv):
    tokens = list(sys.argv[1:] if argv is None else argv)
    # Determine top-level subcommand (ignoring leading global flags)
    top_cmd = None
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t == '--':
            break
        if t in ('--json', '--no-session', '--if-idle'):
            i += 1
        elif t in ('--tv', '--timeout'):
            i += 2
        elif t.startswith(('--tv=', '--timeout=')):
            i += 1
        elif t.startswith('-'):
            i += 1
        else:
            top_cmd = t
            break

    val_flags = ('--timeout',) if top_cmd == 'config' else ('--tv', '--timeout')
    tokens = _hoist_flags(
        tokens,
        bool_flags=('--json', '--no-session', '--if-idle'),
        value_flags=val_flags,
        stop_at_cmds=('exec',),
    )

    # Also allow `tv moonfin <subcmd> --user ... --password-fd ...`
    if top_cmd == 'moonfin':
        try:
            idx = tokens.index('moonfin')
        except ValueError:
            idx = -1
        if idx >= 0:
            after = _hoist_flags(
                tokens[idx + 1:],
                bool_flags=('--password-stdin',),
                value_flags=('--jellyfin-url', '--api-key', '--user', '--password-fd', '--device', '--wait'),
            )
            tokens = tokens[:idx + 1] + after
    return tokens


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(_normalize_argv(argv))
    try:
        if args.cmd == 'config':
            return cmd_config(args)
        host = tv_config.resolve_host(args.tv)
        client = TVClient(host, use_session=not args.no_session, timeout=args.timeout)

        if args.cmd == 'status':
            return cmd_status(client, args)
        if args.cmd == 'apps':
            return cmd_apps(client, args)
        if args.cmd == 'launch':
            return cmd_launch(client, args)
        if args.cmd == 'close':
            return cmd_close(client, args)
        if args.cmd == 'close-bg':
            return cmd_close_bg(client, args)
        if args.cmd in ('youtube', 'yt'):
            return cmd_youtube(client, args)
        if args.cmd in ('play', 'pause', 'play-pause', 'stop', 'next', 'prev', 'rewind', 'ff'):
            return cmd_playback(client, args, args.cmd)
        if args.cmd == 'seek':
            return cmd_seek(client, args)
        if args.cmd in ('volume', 'vol'):
            return cmd_volume(client, args)
        if args.cmd == 'mute':
            return cmd_mute(client, args)
        if args.cmd == 'power':
            return cmd_power(client, args)
        if args.cmd == 'standby':
            args.action = 'off'
            return cmd_power(client, args)
        if args.cmd == 'input':
            return cmd_input(client, args)
        if args.cmd == 'key':
            return cmd_key(client, args)
        if args.cmd == 'text':
            return cmd_text(client, args)
        if args.cmd == 'shot':
            return cmd_shot(client, args)
        if args.cmd == 'moonfin':
            return cmd_moonfin(client, args)
        if args.cmd == 'update-moonfin':
            return cmd_update_moonfin(client, args)
        if args.cmd == 'session':
            return cmd_session(client, args)
        if args.cmd == 'exec':
            return cmd_exec(client, args)
        parser.error(f'Unknown command: {args.cmd}')
    except KeyboardInterrupt:
        return 130
    except SystemExit as exc:
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
            return 2
        return exc.code if isinstance(exc.code, int) else 1
    except (ValueError, RuntimeError, SDBError, OSError, TimeoutError, tv_jellyfin.JellyfinError) as error:
        print(f'tv: {error}', file=sys.stderr)
        hint = busy_hint(error)
        if hint:
            print(f'tv: {hint}', file=sys.stderr)
        return 125 if isinstance(error, (SDBError, OSError, TimeoutError)) else 1


if __name__ == '__main__':
    raise SystemExit(main())
