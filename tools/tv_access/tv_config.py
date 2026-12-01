"""Local TV configuration helpers. Never stores passwords or discovers TVs."""
import json
import os
from pathlib import Path
import re
import tempfile

_MAC_RE = re.compile(r'^[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}$')


def config_path():
    override = os.environ.get('TV_ACCESS_CONFIG')
    if override:
        return Path(override).expanduser()
    base = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config'))
    return base / 'tv-access' / 'config.json'


def load_config():
    path = config_path()
    try:
        settings = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise ValueError(f'Cannot load TV configuration at {path}: {error}') from error
    if not isinstance(settings, dict):
        raise ValueError('TV configuration must be a JSON object')
    return settings


def save_config(updates):
    path = config_path()
    settings = load_config()
    for key, value in updates.items():
        if value is None:
            settings.pop(key, None)
        else:
            settings[key] = value
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
        json.dump(settings, stream, indent=2)
        stream.write('\n')
        temp = Path(stream.name)
    os.chmod(temp, 0o600)
    temp.replace(path)
    return path


def resolve_host(explicit=None):
    """Precedence: --tv, TV_HOST, local config. No developer's LAN default."""
    host = explicit if explicit is not None else os.environ.get('TV_HOST')
    if host is None:
        host = load_config().get('tv_host')
    if not isinstance(host, str) or not host or any(c.isspace() for c in host) or any(c in host for c in '\x00/\\'):
        raise ValueError('Specify a TV IP/hostname with --tv, TV_HOST, or config.json tv_host')
    return host


def normalize_mac(mac):
    if not isinstance(mac, str) or not _MAC_RE.fullmatch(mac.strip()):
        raise ValueError(f'Invalid MAC address: {mac!r} (expected AA:BB:CC:DD:EE:FF)')
    return mac.strip().replace('-', ':').upper()


def resolve_mac(explicit=None):
    """Precedence: --mac, TV_MAC, local config tv_mac."""
    mac = explicit if explicit is not None else os.environ.get('TV_MAC')
    if mac is None:
        mac = load_config().get('tv_mac')
    if mac is None:
        return None
    return normalize_mac(mac)


def resolve_jellyfin_url(explicit=None):
    """Precedence: --jellyfin-url, JELLYFIN_URL, local config jellyfin_url."""
    url = explicit if explicit is not None else os.environ.get('JELLYFIN_URL')
    if url is None:
        url = load_config().get('jellyfin_url')
    if url is None:
        return None
    if not isinstance(url, str) or not re.match(r'^https?://[^\s/]+', url.strip()):
        raise ValueError(f'Invalid Jellyfin URL: {url!r}')
    return url.strip().rstrip('/')


def resolve_jellyfin_user(explicit=None):
    user = explicit if explicit is not None else os.environ.get('JELLYFIN_USER')
    if user is None:
        user = load_config().get('jellyfin_user')
    if user is not None and (not isinstance(user, str) or not user.strip()):
        raise ValueError('Invalid Jellyfin username')
    return user.strip() if user else None


def resolve_signing_config(cert_dir=None, author_p12=None, distributor_p12=None, password_file=None):
    """Resolve optional Tizen .p12 signing paths without storing secrets in config."""
    cfg = load_config()
    base = cert_dir or os.environ.get('TV_SIGN_CERT_DIR') or cfg.get('sign_cert_dir')
    base_path = Path(base).expanduser() if base else None

    def pick(explicit, env_key, cfg_key, default_name):
        val = explicit or os.environ.get(env_key) or cfg.get(cfg_key)
        if val:
            return Path(val).expanduser()
        if base_path is not None:
            return base_path / default_name
        return None

    return {
        'author_p12': pick(author_p12, 'TV_SIGN_AUTHOR_P12', 'sign_author_p12', 'author.p12'),
        'distributor_p12': pick(distributor_p12, 'TV_SIGN_DISTRIBUTOR_P12', 'sign_distributor_p12', 'distributor.p12'),
        'password_file': pick(password_file, 'TV_SIGN_PASSWORD_FILE', 'sign_password_file', 'password.txt'),
    }
