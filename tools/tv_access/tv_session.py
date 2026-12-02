#!/usr/bin/env python3
"""Persistent idle-expiring root session client over SDB loopback forwarding.

Starts SdbSession.dll on demand using the same archive-root bootstrap as
tv_sdb.py, then reuses its authenticated loopback socket for sub-100 ms
command execution and fast single-connection file pulls. Never modifies boot
configuration; the TV-side process exits and cleans up after idle expiry or
an explicit stop.
"""
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import struct
import tempfile
import time

from sdb_direct import DirectSDB, SDBError
from tv_sdb import HERE, TOOLS, build_package, exclusive

DEFAULT_IDLE_SECONDS = 900
MAX_PULL_BYTES = 32 * 1024 * 1024


def _cache_dir():
    base = Path(os.environ.get('XDG_CACHE_HOME', Path.home() / '.cache'))
    path = base / 'tv-sdb'
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def _safe_host(host):
    return re.sub(r'[^A-Za-z0-9._-]', '_', host)


def session_state_path(host):
    return _cache_dir() / f'session-{_safe_host(host)}.json'


def load_session(host):
    path = session_state_path(host)
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    port = data.get('port')
    key_hex = data.get('key')
    if not isinstance(port, int) or not 1024 <= port <= 65535:
        return None
    if not isinstance(key_hex, str) or len(key_hex) != 64:
        return None
    try:
        key = bytes.fromhex(key_hex)
    except ValueError:
        return None
    if len(key) != 32:
        return None
    return {
        'host': host,
        'port': port,
        'key': key,
        'key_hex': key_hex,
        'dir': data.get('dir', ''),
        'idle': data.get('idle', DEFAULT_IDLE_SECONDS),
        'started': data.get('started', 0),
    }


def save_session(host, info):
    path = session_state_path(host)
    payload = {
        'host': host,
        'port': info['port'],
        'key': info['key_hex'],
        'dir': info['dir'],
        'idle': info['idle'],
        'started': info['started'],
    }
    fd, tmp_name = tempfile.mkstemp(prefix='.session-', dir=path.parent)
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(payload, stream, indent=2)
            stream.write('\n')
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def clear_session(host):
    try:
        session_state_path(host).unlink()
    except FileNotFoundError:
        pass


def write_all(conn, data):
    for offset in range(0, len(data), 4000):
        conn.write(data[offset:offset + 4000])


def _ping_unlocked(host, session, timeout=5):
    with DirectSDB(host, timeout=timeout) as conn:
        conn.open('tcp:' + str(session['port']))
        write_all(conn, session['key'] + b'PING')
        magic, uid, remaining = struct.unpack('<4sII', conn.read(12))
        if magic != b'PONG' or uid != 0:
            raise SDBError(f'Unexpected session ping reply: {magic!r} uid={uid}')
        return {'uid': uid, 'idle_remaining': remaining, 'port': session['port']}


def _start_unlocked(host, idle=DEFAULT_IDLE_SECONDS):
    if not 10 <= idle <= 86400:
        raise ValueError('idle timeout must be 10–86400 seconds')
    # Verify SDB reachability first.
    with DirectSDB(host):
        pass
    job = 'archive-root-' + secrets.token_hex(8)
    directory = TOOLS + '/' + job
    port = 22000 + secrets.randbelow(4000)
    key = secrets.token_bytes(32)
    helper = HERE / 'build/SdbSession.dll'
    if not helper.is_file():
        raise RuntimeError('Missing build/SdbSession.dll; run tools/tv_access/build.sh --runner-only')
    launch = (
        f'D={shlex.quote(directory)}\n'
        'if ! mkdir "$D/run.once" 2>/dev/null; then exit 0; fi\n'
        f'(nohup /usr/bin/dotnet "$D/SdbSession.dll" "$D" {port} {idle} '
        '< /dev/null > "$D/session.log" 2>&1 &)\n'
        'exit 0\n'
    ).encode()
    with tempfile.TemporaryDirectory(prefix='tv-sdb-session-') as work:
        public, passwd, archive, signature = build_package(work, launch)
        payloads = HERE / 'bootstrap'
        runtime = (payloads / 'SamsungTvArchiveRoot.runtimeconfig.json').read_bytes()
        files = [
            ('SamsungTvArchiveRoot.dll', (payloads / 'SamsungTvArchiveRoot.dll').read_bytes(), 0o644),
            ('SamsungTvArchiveRoot.runtimeconfig.json', runtime, 0o644),
            ('SdbSession.dll', helper.read_bytes(), 0o644),
            ('SdbSession.runtimeconfig.json', runtime, 0o644),
            ('public.pem', Path(public).read_bytes(), 0o644),
            ('passwd', Path(passwd).read_bytes(), 0o644),
            ('session.key', key, 0o600),
        ]
        with DirectSDB(host) as client:
            client.execute_sdk(f'mkdir -p {directory} {TOOLS}/on-demand')
        for name, data, mode in files:
            with DirectSDB(host) as client:
                client.push(data, directory + '/' + name, mode)
        for suffix, local_path in [('.tar.gz', archive), ('.tar.gz.signature', signature)]:
            with DirectSDB(host) as client:
                client.push(Path(local_path).read_bytes(), TOOLS + '/on-demand/' + job + suffix, 0o644)
    with DirectSDB(host, timeout=30) as client:
        client.execute_sdk(
            f'/usr/bin/dotnet {directory}/SamsungTvArchiveRoot.dll {job} > {directory}/bootstrap.log 2>&1'
        )
    session = {
        'host': host,
        'port': port,
        'key': key,
        'key_hex': key.hex(),
        'dir': directory,
        'idle': idle,
        'started': int(time.time()),
    }
    deadline = time.monotonic() + 25
    last_error = None
    while time.monotonic() < deadline:
        try:
            _ping_unlocked(host, session, timeout=5)
            save_session(host, session)
            return session
        except (SDBError, OSError, TimeoutError) as error:
            last_error = error
            time.sleep(0.15)
    raise RuntimeError(f'SdbSession did not start ({job}); last error: {last_error}') from last_error


def _ensure_session_unlocked(host, idle=DEFAULT_IDLE_SECONDS):
    session = load_session(host)
    if session is not None:
        return session, False
    return _start_unlocked(host, idle=idle), True


def _connect_session_unlocked(host, timeout, auto_start=True, idle=DEFAULT_IDLE_SECONDS):
    """Open an SDB tcp: channel to the active session, starting one if stale."""
    session = load_session(host)
    if session is not None:
        conn = DirectSDB(host, timeout=timeout)
        try:
            conn.__enter__()
            conn.open('tcp:' + str(session['port']))
            return conn, session
        except (SDBError, OSError, TimeoutError):
            conn.__exit__(None, None, None)
            clear_session(host)
            if not auto_start:
                raise
    elif not auto_start:
        raise SDBError('No active TV session')
    session = _start_unlocked(host, idle=idle)
    conn = DirectSDB(host, timeout=timeout)
    try:
        conn.__enter__()
        conn.open('tcp:' + str(session['port']))
        return conn, session
    except BaseException:
        conn.__exit__(None, None, None)
        raise


def start(host, idle=DEFAULT_IDLE_SECONDS):
    with exclusive():
        existing = load_session(host)
        if existing is not None:
            try:
                info = _ping_unlocked(host, existing)
                info['reused'] = True
                return info
            except (SDBError, OSError, TimeoutError):
                clear_session(host)
        session = _start_unlocked(host, idle=idle)
        info = _ping_unlocked(host, session)
        info['reused'] = False
        return info


def status(host):
    with exclusive():
        session = load_session(host)
        if session is None:
            return {'active': False}
        try:
            info = _ping_unlocked(host, session)
            info['active'] = True
            return info
        except (SDBError, OSError, TimeoutError):
            clear_session(host)
            return {'active': False}


def stop(host):
    with exclusive():
        session = load_session(host)
        if session is None:
            return False
        try:
            with DirectSDB(host, timeout=5) as conn:
                conn.open('tcp:' + str(session['port']))
                try:
                    write_all(conn, session['key'] + b'STOP')
                except SDBError:
                    # SdbSession replies BYE1 and immediately closes its socket;
                    # sdbd may deliver WRTE(BYE1)+CLSE before the WRTE OKAY.
                    if bytes(conn.buffer[:4]) == b'BYE1':
                        return True
                    raise
                reply = conn.read(4)
                if reply != b'BYE1':
                    raise SDBError(f'Unexpected stop reply: {reply!r}')
            return True
        except (SDBError, OSError, TimeoutError):
            return False
        finally:
            clear_session(host)


def execute(host, command, timeout=45, auto_start=True, idle=DEFAULT_IDLE_SECONDS):
    """Run one root shell command via the persistent session.

    Never retries after the EXEC frame has been submitted.
    """
    if not 1 <= timeout <= 300:
        raise ValueError('timeout must be 1–300')
    cmd_bytes = command.encode('utf-8')
    if len(cmd_bytes) > 65536 or b'\x00' in cmd_bytes:
        raise ValueError('command must be NUL-free and <= 64 KiB')
    with exclusive():
        conn, session = _connect_session_unlocked(
            host, timeout=timeout + 20, auto_start=auto_start, idle=idle
        )
        try:
            frame = session['key'] + b'EXEC' + struct.pack('<II', timeout, len(cmd_bytes)) + cmd_bytes
            write_all(conn, frame)
            magic, code, outlen, errlen, flags, uid = struct.unpack('<4siIIII', conn.read(24))
            if magic != b'TSR1' or uid != 0 or outlen > 1048576 or errlen > 1048576:
                raise SDBError(f'Invalid session response: magic={magic!r} uid={uid}')
            stdout = conn.read(outlen)
            stderr = conn.read(errlen)
            return code, stdout, stderr, flags
        finally:
            conn.__exit__(None, None, None)


def pull_file(host, remote_path, timeout=30, auto_start=True, idle=DEFAULT_IDLE_SECONDS):
    """Pull a file up to 32 MiB from the TV in a single session request."""
    path_bytes = remote_path.encode('utf-8')
    if not path_bytes or len(path_bytes) > 4096 or b'\x00' in path_bytes or not remote_path.startswith('/'):
        raise ValueError('remote_path must be an absolute NUL-free path <= 4096 bytes')
    with exclusive():
        conn, session = _connect_session_unlocked(
            host, timeout=timeout + 20, auto_start=auto_start, idle=idle
        )
        try:
            frame = session['key'] + b'PULL' + struct.pack('<I', len(path_bytes)) + path_bytes
            write_all(conn, frame)
            magic, size = struct.unpack('<4sI', conn.read(8))
            if magic == b'ERR1':
                msg = conn.read(min(size, 4096)).decode(errors='replace')
                raise SDBError(f'TV pull failed: {msg}')
            if magic != b'OK01' or size > MAX_PULL_BYTES:
                raise SDBError(f'Invalid pull header: {magic!r} size={size}')
            out = bytearray()
            remaining = size
            while remaining > 0:
                chunk = conn.read(min(remaining, 65536))
                out.extend(chunk)
                remaining -= len(chunk)
            return bytes(out)
        finally:
            conn.__exit__(None, None, None)


def push_file(host, data, remote_path, mode=0o644, timeout=120):
    """Push bytes to the TV via direct SDB sync:."""
    with exclusive():
        with DirectSDB(host, timeout=timeout) as client:
            client.push(data, remote_path, mode=mode)
