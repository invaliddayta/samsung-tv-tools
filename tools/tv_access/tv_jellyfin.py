"""Pure-stdlib Jellyfin REST client for Moonfin session discovery and remote playback.

Supports both API keys (JELLYFIN_API_KEY / --api-key) and username+password
authentication (password via stdin/fd/env, never written to disk or argv).
"""
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

TICKS_PER_SECOND = 10_000_000


class JellyfinError(RuntimeError):
    """Raised on Jellyfin HTTP, auth, or resolution failures."""


def seconds_to_ticks(seconds):
    val = float(seconds)
    if val < 0:
        raise ValueError('Timestamp cannot be negative')
    return int(round(val * TICKS_PER_SECOND))


def ticks_to_seconds(ticks):
    return float(ticks) / TICKS_PER_SECOND


def parse_timestamp(spec):
    """Parse '90', '1:30', '01:02:03', '+30', or '-15'.

    Returns (mode, seconds) where mode is 'absolute' or 'relative'.
    """
    if spec is None:
        raise ValueError('Timestamp is required')
    s = str(spec).strip()
    if not s:
        raise ValueError('Timestamp cannot be empty')
    mode = 'absolute'
    sign = 1.0
    if s[0] in ('+', '-'):
        mode = 'relative'
        sign = -1.0 if s[0] == '-' else 1.0
        s = s[1:].strip()
    if ':' in s:
        parts = s.split(':')
        if len(parts) not in (2, 3) or not all(re.fullmatch(r'\d+(?:\.\d+)?', p) for p in parts):
            raise ValueError(f'Invalid timestamp: {spec!r}')
        nums = [float(p) for p in parts]
        total = nums[0] * 60 + nums[1] if len(nums) == 2 else nums[0] * 3600 + nums[1] * 60 + nums[2]
    else:
        if not re.fullmatch(r'\d+(?:\.\d+)?', s):
            raise ValueError(f'Invalid timestamp: {spec!r}')
        total = float(s)
    return mode, sign * total


def _auth_header(token=None, device_id=None):
    did = device_id or f'tv-cli-{socket.gethostname()}'
    parts = [
        'MediaBrowser Client="samsung-tv-tools"',
        'Device="CLI"',
        f'DeviceId="{did}"',
        'Version="1.0.0"',
    ]
    if token:
        parts.append(f'Token="{token}"')
    return ', '.join(parts)


class JellyfinClient:
    def __init__(self, base_url, token=None, user_id=None, timeout=15.0):
        if not base_url:
            raise ValueError('Jellyfin base URL is required')
        self.base_url = base_url.rstrip('/')
        self.token = token
        self.user_id = user_id
        self.timeout = timeout

    def _request(self, method, path, params=None, body=None):
        url = self.base_url + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url += '?' + urllib.parse.urlencode(clean)
        headers = {
            'Accept': 'application/json',
            'Authorization': _auth_header(self.token),
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                if not raw:
                    return None
                return json.loads(raw.decode('utf-8', errors='replace'))
        except urllib.error.HTTPError as error:
            detail = ''
            try:
                detail = error.read().decode('utf-8', errors='replace')[:200]
            except OSError:
                pass
            raise JellyfinError(f'Jellyfin HTTP {error.code} on {method} {path}: {detail}') from error
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as error:
            raise JellyfinError(f'Jellyfin request failed ({method} {path}): {error}') from error

    def authenticate_by_name(self, username, password):
        payload = {'Username': username, 'Pw': password}
        data = self._request('POST', '/Users/AuthenticateByName', body=payload)
        if not isinstance(data, dict) or not data.get('AccessToken'):
            raise JellyfinError('Jellyfin authentication did not return an AccessToken')
        self.token = data['AccessToken']
        user = data.get('User') or {}
        if user.get('Id'):
            self.user_id = user['Id']
        return {'user_id': self.user_id, 'user_name': user.get('Name')}

    def ensure_user_id(self):
        if self.user_id:
            return self.user_id
        me = self._request('GET', '/Users/Me')
        if isinstance(me, dict) and me.get('Id'):
            self.user_id = me['Id']
            return self.user_id
        users = self._request('GET', '/Users')
        if isinstance(users, list) and users and users[0].get('Id'):
            self.user_id = users[0]['Id']
            return self.user_id
        raise JellyfinError('Unable to determine Jellyfin user ID')

    def list_sessions(self):
        data = self._request('GET', '/Sessions')
        return data if isinstance(data, list) else []

    def find_moonfin_session(self, device_hint=None):
        """Find the active Moonfin/Tizen remote-controllable session."""
        sessions = self.list_sessions()
        hint = (device_hint or '').lower()

        def score(s):
            client = str(s.get('Client') or '').lower()
            device = str(s.get('DeviceName') or '').lower()
            supports = bool(s.get('SupportsRemoteControl'))
            pts = 0
            if supports:
                pts += 100
            if 'moonfin' in client:
                pts += 50
            elif 'jellyfin' in client or 'tizen' in device or 'samsung' in device:
                pts += 20
            if hint and (hint in device or hint in client or hint == str(s.get('Id') or '').lower()):
                pts += 80
            if s.get('IsActive'):
                pts += 10
            return (pts, str(s.get('LastActivityDate') or ''))

        candidates = [
            s for s in sessions
            if s.get('SupportsRemoteControl') and (
                'moonfin' in str(s.get('Client') or '').lower()
                or (hint and (hint in str(s.get('DeviceName') or '').lower() or hint == str(s.get('Id') or '').lower()))
            )
        ]
        if not candidates:
            return None
        candidates.sort(key=score, reverse=True)
        return candidates[0]

    def search_items(self, query, item_types=None, limit=15):
        uid = self.ensure_user_id()
        params = {
            'SearchTerm': query,
            'Recursive': 'true',
            'Limit': limit,
            'Fields': 'Overview,MediaStreams,Path',
        }
        if item_types:
            params['IncludeItemTypes'] = ','.join(item_types) if isinstance(item_types, (list, tuple)) else item_types
        data = self._request('GET', f'/Users/{uid}/Items', params=params)
        return (data or {}).get('Items', [])

    def find_episode(self, series_query, season, episode):
        """Resolve a series by name/ID and return the matching Episode item dict."""
        uid = self.ensure_user_id()
        # Accept a 32-hex Jellyfin item ID directly
        if re.fullmatch(r'[0-9a-fA-F]{32}', series_query):
            series_id = series_query
            series_name = series_query
        else:
            matches = self.search_items(series_query, item_types=['Series'], limit=10)
            if not matches:
                raise JellyfinError(f'Series not found in Jellyfin: {series_query!r}')
            ql = series_query.lower()
            exact = [m for m in matches if str(m.get('Name') or '').lower() == ql]
            series = exact[0] if exact else matches[0]
            series_id = series['Id']
            series_name = series.get('Name', series_id)
        data = self._request(
            'GET',
            f'/Shows/{series_id}/Episodes',
            params={'Season': int(season), 'UserId': uid, 'Fields': 'MediaStreams'},
        )
        items = (data or {}).get('Items', [])
        for item in items:
            if item.get('IndexNumber') == int(episode) and item.get('ParentIndexNumber') == int(season):
                return item
        for item in items:
            if item.get('IndexNumber') == int(episode):
                return item
        raise JellyfinError(f'Episode S{int(season):02d}E{int(episode):02d} not found for {series_name!r}')

    def resolve_playable_item(self, query, season=None, episode=None, item_type=None):
        """Resolve a movie, episode, or raw 32-hex Jellyfin ItemId."""
        if season is not None or episode is not None:
            if season is None or episode is None:
                raise ValueError('Both --season and --episode must be provided together')
            return self.find_episode(query, season, episode)
        if re.fullmatch(r'[0-9a-fA-F]{32}', query):
            uid = self.ensure_user_id()
            return self._request('GET', f'/Users/{uid}/Items/{query}')
        types = None
        if item_type:
            type_map = {'movie': 'Movie', 'episode': 'Episode', 'series': 'Series', 'audio': 'Audio'}
            types = [type_map.get(item_type.lower(), item_type)]
        else:
            types = ['Movie', 'Episode', 'Series']
        items = self.search_items(query, item_types=types, limit=15)
        if not items:
            raise JellyfinError(f'No Jellyfin items matching {query!r}')
        ql = query.lower()
        exact = [i for i in items if str(i.get('Name') or '').lower() == ql]
        chosen = exact[0] if exact else items[0]
        # If the top match is a Series and no season/episode was specified, pick NextUp or S01E01
        if chosen.get('Type') == 'Series':
            uid = self.ensure_user_id()
            nxt = self._request('GET', '/Shows/NextUp', params={'SeriesId': chosen['Id'], 'UserId': uid, 'Limit': 1})
            nxt_items = (nxt or {}).get('Items', [])
            if nxt_items:
                return nxt_items[0]
            return self.find_episode(chosen['Id'], 1, 1)
        return chosen

    def play_items(self, session_id, item_ids, play_command='PlayNow', start_ticks=None, audio_index=None, subtitle_index=None):
        if isinstance(item_ids, str):
            item_ids = [item_ids]
        params = {
            'PlayCommand': play_command,
            'ItemIds': ','.join(item_ids),
        }
        if start_ticks is not None:
            params['StartPositionTicks'] = int(start_ticks)
        if audio_index is not None:
            params['AudioStreamIndex'] = int(audio_index)
        if subtitle_index is not None:
            params['SubtitleStreamIndex'] = int(subtitle_index)
        return self._request('POST', f'/Sessions/{session_id}/Playing', params=params)

    def send_playstate(self, session_id, command, seek_ticks=None):
        params = {}
        if seek_ticks is not None:
            params['SeekPositionTicks'] = int(seek_ticks)
        return self._request('POST', f'/Sessions/{session_id}/Playing/{command}', params=params)

    def send_general_command(self, session_id, name, arguments=None):
        body = {'Name': name}
        if arguments:
            body['Arguments'] = {str(k): str(v) for k, v in arguments.items()}
        return self._request('POST', f'/Sessions/{session_id}/Command', body=body)


def read_secret_from_fd(fd):
    """Read a single secret line from an open file descriptor without logging."""
    with os.fdopen(os.dup(int(fd)), 'r', encoding='utf-8', errors='replace') as stream:
        return stream.readline().rstrip('\r\n')
