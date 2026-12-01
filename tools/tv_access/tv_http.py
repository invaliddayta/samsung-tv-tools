"""Local LAN HTTP (:8001), UPnP RenderingControl/AVTransport (:9197), and WoL helpers.

Uses Python's standard library only. Never discovers TVs or sends traffic to
anything other than the explicitly configured TV address/MAC.
"""
import ipaddress
import json
import socket
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

from tv_config import normalize_mac

_SOAP_ENVELOPE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
    '<s:Body><u:{action} xmlns:u="urn:schemas-upnp-org:service:{service}:1">'
    '{body}</u:{action}></s:Body></s:Envelope>'
)


def get_device_info(host, timeout=2.0):
    """Query Samsung TV REST API (:8001/api/v2/). Returns dict or None if unreachable."""
    url = f'http://{host}:8001/api/v2/'
    req = urllib.request.Request(url, headers={'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8', errors='replace'))
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return None


def get_app_rest_status(host, store_app_id, timeout=2.0):
    """Query REST app status (:8001/api/v2/applications/<id>)."""
    url = f'http://{host}:8001/api/v2/applications/{store_app_id}'
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8', errors='replace'))
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return None


def upnp_action(host, service, action, params=None, timeout=2.0):
    """Invoke a Samsung DMR UPnP SOAP action on port 9197 and return response elements."""
    params = params or {}
    body = ''.join(f'<{k}>{xml_escape(str(v))}</{k}>' for k, v in params.items())
    payload = _SOAP_ENVELOPE.format(service=service, action=action, body=body).encode('utf-8')
    url = f'http://{host}:9197/upnp/control/{service}1'
    headers = {
        'Content-Type': 'text/xml; charset="utf-8"',
        'SOAPAction': f'"urn:schemas-upnp-org:service:{service}:1#{action}"',
    }
    req = urllib.request.Request(url, data=payload, headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        xml_bytes = resp.read()
    root = ET.fromstring(xml_bytes)
    result = {}
    for elem in root.iter():
        tag = elem.tag.rsplit('}', 1)[-1]
        if elem.text is not None and elem.text.strip():
            result[tag] = elem.text.strip()
    return result


def get_volume(host, timeout=2.0):
    """Return current TV volume (0–100) via UPnP RenderingControl, or None."""
    try:
        res = upnp_action(host, 'RenderingControl', 'GetVolume', {'InstanceID': 0, 'Channel': 'Master'}, timeout=timeout)
        return int(res['CurrentVolume']) if 'CurrentVolume' in res else None
    except (urllib.error.URLError, OSError, TimeoutError, ValueError, ET.ParseError):
        return None


def get_mute(host, timeout=2.0):
    """Return current TV mute state (bool) via UPnP RenderingControl, or None."""
    try:
        res = upnp_action(host, 'RenderingControl', 'GetMute', {'InstanceID': 0, 'Channel': 'Master'}, timeout=timeout)
        if 'CurrentMute' not in res:
            return None
        return res['CurrentMute'].lower() in ('1', 'true')
    except (urllib.error.URLError, OSError, TimeoutError, ValueError, ET.ParseError):
        return None


def set_volume_upnp(host, volume, timeout=2.0):
    """Attempt UPnP SetVolume (0–100). Caller should verify via get_volume()."""
    level = max(0, min(100, int(volume)))
    upnp_action(
        host,
        'RenderingControl',
        'SetVolume',
        {'InstanceID': 0, 'Channel': 'Master', 'DesiredVolume': level},
        timeout=timeout,
    )


def set_mute_upnp(host, muted, timeout=2.0):
    """Attempt UPnP SetMute. Caller should verify via get_mute()."""
    upnp_action(
        host,
        'RenderingControl',
        'SetMute',
        {'InstanceID': 0, 'Channel': 'Master', 'DesiredMute': 1 if muted else 0},
        timeout=timeout,
    )


def get_transport_state(host, timeout=2.0):
    """Return UPnP AVTransport CurrentTransportState (e.g. PLAYING, NO_MEDIA_PRESENT), or None."""
    try:
        res = upnp_action(host, 'AVTransport', 'GetTransportInfo', {'InstanceID': 0}, timeout=timeout)
        return res.get('CurrentTransportState')
    except (urllib.error.URLError, OSError, TimeoutError, ValueError, ET.ParseError):
        return None


def build_magic_packet(mac):
    """Build standard 102-byte Wake-on-LAN magic packet."""
    clean = normalize_mac(mac)
    raw = bytes.fromhex(clean.replace(':', ''))
    return b'\xff' * 6 + raw * 16


def _wol_targets(host=None, broadcast=None):
    targets = []
    if broadcast:
        targets.append((broadcast, 9))
        targets.append((broadcast, 7))
    elif host:
        try:
            addr = ipaddress.IPv4Address(host)
            net = ipaddress.IPv4Network(f'{addr}/24', strict=False)
            bcast = str(net.broadcast_address)
            targets.extend([(bcast, 9), (bcast, 7), (str(addr), 9)])
        except ValueError:
            pass
    targets.append(('255.255.255.255', 9))
    seen = []
    for t in targets:
        if t not in seen:
            seen.append(t)
    return seen


def send_wol(mac, host=None, broadcast=None, count=3, interval=0.1):
    """Send Wake-on-LAN magic packets to wake a sleeping Samsung TV."""
    packet = build_magic_packet(mac)
    targets = _wol_targets(host=host, broadcast=broadcast)
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for i in range(count):
            for addr in targets:
                try:
                    sock.sendto(packet, addr)
                    sent += 1
                except OSError:
                    pass
            if i + 1 < count and interval > 0:
                time.sleep(interval)
    return sent


def wait_for_tcp(host, port, timeout=15.0, interval=0.25):
    """Poll a TCP port until connectable or timeout expires. Returns True/False."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=min(1.5, max(0.2, deadline - time.monotonic()))):
                return True
        except OSError:
            time.sleep(interval)
    return False
