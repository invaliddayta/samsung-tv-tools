"""Moonfin Tizen release check and safe in-place updater (preserves login/settings).

Downloads the official Moonfin Tizen .wgt from GitHub Releases, verifies its
SHA-256 digest and config.xml, backs up /opt/usr/apps/MoonfinApp and
/opt/usr/home/owner/apps_rw/MoonfinApp locally before modifying the TV, signs
the .wgt offline with user-supplied Tizen .p12 certs, and performs an in-place
`pkgcmd -i -t wgt` upgrade without uninstalling.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import tizen_sign
from tv_parse import parse_pkginfo, parse_topvwins, parse_running_apps

DEFAULT_MOONFIN_REPO = 'Moonfin-Client/Smart-TV'
MOONFIN_PACKAGE = 'MoonfinApp'
MOONFIN_APP_ID = 'MoonfinApp.moonfin'
MOONFIN_SERVICE_ID = 'MoonfinApp.service'


def version_tuple(version_str):
    """Parse a semantic version like 'v3.1.1' or '2.9.0' into an int tuple."""
    if not version_str:
        return ()
    cleaned = str(version_str).strip().lstrip('vV')
    nums = re.findall(r'\d+', cleaned)
    return tuple(int(n) for n in nums)


def select_tizen_wgt_asset(assets):
    """Pick the regular Tizen .wgt release asset from GitHub release assets list."""
    wgt_assets = [a for a in assets if str(a.get('name', '')).lower().endswith('.wgt')]
    regular = [a for a in wgt_assets if 'tizen' in a['name'].lower() and 'regular' in a['name'].lower()]
    if regular:
        return regular[0]
    tizen = [a for a in wgt_assets if 'tizen' in a['name'].lower()]
    if tizen:
        return tizen[0]
    if wgt_assets:
        return wgt_assets[0]
    return None


def fetch_release(repo=DEFAULT_MOONFIN_REPO, tag=None, timeout=20.0):
    """Fetch GitHub release metadata for Moonfin Tizen."""
    if tag:
        clean_tag = tag.strip()
        url = f'https://api.github.com/repos/{repo}/releases/tags/{clean_tag}'
    else:
        url = f'https://api.github.com/repos/{repo}/releases/latest'
    req = urllib.request.Request(
        url,
        headers={
            'Accept': 'application/vnd.github+json',
            'User-Agent': 'samsung-tv-tools/tv-update-moonfin',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8', errors='replace'))
    except urllib.error.HTTPError as error:
        if tag and not tag.startswith('v') and error.code == 404:
            return fetch_release(repo=repo, tag='v' + tag, timeout=timeout)
        raise RuntimeError(f'GitHub release lookup failed ({error.code}) for {url}') from error
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as error:
        raise RuntimeError(f'GitHub release lookup failed: {error}') from error

    asset = select_tizen_wgt_asset(data.get('assets') or [])
    if not asset:
        raise RuntimeError(f'No Tizen .wgt asset found in release {data.get("tag_name")}')
    digest_raw = str(asset.get('digest') or '')
    sha256 = digest_raw.split(':', 1)[1] if digest_raw.startswith('sha256:') else None
    tag_name = str(data.get('tag_name') or '')
    return {
        'repo': repo,
        'tag': tag_name,
        'version': tag_name.lstrip('vV'),
        'published_at': data.get('published_at'),
        'asset_name': asset['name'],
        'asset_url': asset['browser_download_url'],
        'asset_size': asset.get('size'),
        'sha256': sha256,
    }


def verify_wgt_archive(wgt_path, expected_package=MOONFIN_PACKAGE):
    """Validate that a .wgt archive is a valid zip containing config.xml for MoonfinApp."""
    path = Path(wgt_path)
    with zipfile.ZipFile(path, 'r') as zf:
        if 'config.xml' not in zf.namelist():
            raise ValueError(f'{path.name} is missing config.xml')
        xml_bytes = zf.read('config.xml')
    root = ET.fromstring(xml_bytes)
    version = root.attrib.get('version', '')
    pkg = None
    app_id = None
    for elem in root.iter():
        if elem.tag.endswith('application'):
            pkg = elem.attrib.get('package')
            app_id = elem.attrib.get('id')
            break
    if expected_package and pkg != expected_package:
        raise ValueError(f'Unexpected Tizen package {pkg!r} (expected {expected_package!r})')
    return {'package': pkg, 'app_id': app_id, 'version': version}


def download_wgt(url, dest_path, expected_sha256=None, timeout=120.0):
    """Download a .wgt file and optionally verify its SHA-256 digest."""
    req = urllib.request.Request(url, headers={'User-Agent': 'samsung-tv-tools/tv-update-moonfin'})
    hasher = hashlib.sha256()
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_suffix(dest.suffix + '.part')
    size = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(partial, 'wb') as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                hasher.update(chunk)
                size += len(chunk)
        digest = hasher.hexdigest()
        if expected_sha256 and digest.lower() != expected_sha256.lower():
            raise RuntimeError(f'SHA-256 mismatch for {dest.name}: got {digest}, expected {expected_sha256}')
        os.replace(partial, dest)
        return {'path': str(dest), 'size': size, 'sha256': digest}
    except BaseException:
        try:
            partial.unlink()
        except OSError:
            pass
        raise


def get_installed_moonfin(run_fn):
    """Query installed MoonfinApp metadata from the TV."""
    code, out, err = run_fn(f'pkginfo --pkg {MOONFIN_PACKAGE}', timeout=20)
    if code != 0:
        return {'installed': False, 'version': None, 'raw': (out + err).strip()}
    info = parse_pkginfo(out)
    return {
        'installed': bool(info.get('version')),
        'version': info.get('version'),
        'mainappid': info.get('mainappid', MOONFIN_APP_ID),
        'root_path': info.get('root_path', f'/opt/usr/apps/{MOONFIN_PACKAGE}'),
        'install_time': info.get('install_time'),
    }


def check_update(run_fn, repo=DEFAULT_MOONFIN_REPO, tag=None):
    """Compare installed Moonfin version on the TV against GitHub Releases."""
    installed = get_installed_moonfin(run_fn)
    release = fetch_release(repo=repo, tag=tag)
    inst_ver = installed.get('version')
    latest_ver = release['version']
    update_available = True
    if inst_ver and version_tuple(inst_ver) >= version_tuple(latest_ver):
        update_available = False
    return {
        'installed': installed,
        'latest': release,
        'update_available': update_available,
    }


def perform_upgrade(
    run_fn,
    pull_fn,
    push_fn,
    author_p12,
    distributor_p12,
    author_password,
    distributor_password=None,
    repo=DEFAULT_MOONFIN_REPO,
    tag=None,
    wgt_file=None,
    backup_dir=None,
    force=False,
    skip_backup=False,
):
    """Safely upgrade Moonfin in-place while preserving Jellyfin login and settings."""
    if not author_p12 or not Path(author_p12).is_file():
        raise ValueError(f'Author certificate .p12 not found: {author_p12}')
    if not distributor_p12 or not Path(distributor_p12).is_file():
        raise ValueError(f'Distributor certificate .p12 not found: {distributor_p12}')
    if not author_password:
        raise ValueError('Certificate password is required to sign the Tizen .wgt package')

    # 1. Check TV state: refuse if Moonfin is in foreground unless --force
    code, state_out, _ = run_fn(
        'enlightenment_info -topvwins 2>/dev/null; echo "===APPS==="; app_launcher -S 2>/dev/null',
        timeout=15,
    )
    if code == 0:
        parts = state_out.split('===APPS===', 1)
        wins = parse_topvwins(parts[0])
        running = parse_running_apps(parts[1] if len(parts) > 1 else '')
        pid_map = {a['pid']: a['app_id'] for a in running}
        fg_appid = pid_map.get(wins.get('foreground_pid'))
        if not force and fg_appid == MOONFIN_APP_ID:
            raise RuntimeError('Moonfin is currently in the foreground; close it first or pass --force')

    installed = get_installed_moonfin(run_fn)
    old_ver = installed.get('version') or 'unknown'

    with tempfile.TemporaryDirectory(prefix='tv-moonfin-upgrade-') as work:
        work_path = Path(work)
        if wgt_file:
            raw_wgt = Path(wgt_file)
            if not raw_wgt.is_file():
                raise ValueError(f'Local .wgt file not found: {raw_wgt}')
            release = None
        else:
            release = fetch_release(repo=repo, tag=tag)
            if not force and installed.get('version') and version_tuple(installed['version']) >= version_tuple(release['version']):
                return {
                    'upgraded': False,
                    'reason': 'already_up_to_date',
                    'before_version': installed['version'],
                    'after_version': installed['version'],
                    'latest_version': release['version'],
                }
            raw_wgt = work_path / release['asset_name']
            download_wgt(release['asset_url'], raw_wgt, expected_sha256=release.get('sha256'))

        meta = verify_wgt_archive(raw_wgt, expected_package=MOONFIN_PACKAGE)

        # 2. Stop Moonfin app & service, back up existing package + apps_rw data
        backup_saved = None
        if not skip_backup and installed.get('installed'):
            ts = time.strftime('%Y%m%d-%H%M%S')
            remote_backup = f'/tmp/moonfin-{old_ver}-{ts}.tar.gz'
            c, out, err = run_fn(
                f'app_launcher -t {MOONFIN_APP_ID} 2>/dev/null || true\n'
                f'app_launcher -t {MOONFIN_SERVICE_ID} 2>/dev/null || true\n'
                'sleep 0.5\n'
                f'rm -f {remote_backup}\n'
                f'tar -czf {remote_backup} -C / opt/usr/apps/{MOONFIN_PACKAGE} opt/usr/home/owner/apps_rw/{MOONFIN_PACKAGE}\n',
                timeout=60,
            )
            if c != 0:
                raise RuntimeError(f'Failed to create Moonfin backup on TV: {err or out}')
            try:
                backup_bytes = pull_fn(remote_backup, timeout=90)
            finally:
                run_fn(f'rm -f {remote_backup}', timeout=15)
            dest_dir = Path(backup_dir) if backup_dir else (Path.home() / '.local/state/tv-access/backups')
            dest_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            backup_path = dest_dir / f'moonfin-{old_ver}-{ts}-backup.tar.gz'
            fd = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'wb') as fh:
                fh.write(backup_bytes)
            chk = subprocess.run(['tar', '-tzf', str(backup_path)], capture_output=True, text=True)
            if chk.returncode != 0:
                raise RuntimeError(f'Local backup verification failed for {backup_path}')
            backup_saved = str(backup_path)
        else:
            run_fn(
                f'app_launcher -t {MOONFIN_APP_ID} 2>/dev/null || true; '
                f'app_launcher -t {MOONFIN_SERVICE_ID} 2>/dev/null || true',
                timeout=20,
            )

        # 3. Sign .wgt offline
        signed_wgt = work_path / f'moonfin-{meta["version"]}-signed.wgt'
        tizen_sign.sign_archive(
            raw_wgt,
            signed_wgt,
            author_p12,
            distributor_p12,
            author_password,
            distributor_password if distributor_password is not None else author_password,
        )

        # 4. Push signed .wgt and run in-place pkgcmd install
        remote_wgt = f'/home/owner/share/tmp/sdk_tools/moonfin-upgrade-{os.getpid()}.wgt'
        push_fn(signed_wgt.read_bytes(), remote_wgt, mode=0o644, timeout=120)
        c, pkg_out, pkg_err = run_fn(
            f'pkgcmd -i -t wgt -p {remote_wgt}; rc=$?; rm -f {remote_wgt}; exit $rc',
            timeout=120,
        )
        if c != 0:
            raise RuntimeError(f'pkgcmd in-place install failed (exit {c}): {pkg_err or pkg_out}')

        # 5. Verify post-upgrade version and intact Local Storage
        after = get_installed_moonfin(run_fn)
        _, ls_out, _ = run_fn(
            f"ls '/opt/usr/home/owner/apps_rw/{MOONFIN_PACKAGE}/data/Local Storage/leveldb' 2>/dev/null | head -n 5",
            timeout=15,
        )
        return {
            'upgraded': True,
            'before_version': old_ver,
            'after_version': after.get('version'),
            'expected_version': meta['version'],
            'backup_path': backup_saved,
            'leveldb_preserved': bool(ls_out.strip()),
            'pkgcmd_ok': 'val[ok]' in pkg_out,
        }
