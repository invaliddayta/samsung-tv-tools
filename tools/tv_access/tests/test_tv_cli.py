"""Offline unit tests for tv CLI, parsers, HTTP/UPnP/WoL, Jellyfin, Moonfin, SdbSession, and tizen_sign."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tizen_sign
import tv_cli
import tv_config
import tv_http
import tv_jellyfin
import tv_moonfin
import tv_parse
import tv_session
from sdb_direct import SDBError


SAMPLE_TOPVWINS = """Display State: On
  5 0x021f4dd8     18    801   1920  1080      0      0    0   O         24  -1    0    0   1   V     1      DV    0           wrtjs
  5 0x021f4dd8     18    801     1920  1080      0      0    0   O         24  -1    0    0   1   V     1      DV    0           wrtjs
  5 0x023cc6a0     73   6358   1920  1080      0      0    0   X         24  -1    0    0   1   V     1      DV    0           Netflix
"""

SAMPLE_RUNNING = """\t appId (PID)
\t  com.samsung.tv.csfs (443)
\t  org.tizen.tv-viewer (442)
\t  org.tizen.volume-app (439)
\t  org.tizen.netflix-app (6358)
\t  com.samsung.tv.cobalt-yt (6948)
\t  MoonfinApp.moonfin (801)
\t  MoonfinApp.service (28311)
\t  org.tizen.browser (4573)
\t  com.samsung.tv.home.sidebar (2271)
\t  dmr_service_app (3873)
"""

SAMPLE_INSTALLED = """  'Moonfin'\t 'MoonfinApp.moonfin'
  'moonfin_service'\t 'MoonfinApp.service'
  'Prime Video'\t 'org.tizen.primevideo-dummy'
  'Prime Video'\t 'org.tizen.primevideo'
  ''\t 'org.tizen.primevideo_companionapp'
  'Netflix'\t 'org.tizen.netflix-app'
  'Spotify - Music and Podcasts'\t 'rJeHak5zRg.Spotify'
  'Internet'\t 'org.tizen.browser'
  'Youtube'\t 'com.samsung.tv.cobalt-yt'
  'YouTubeTestSuite'\t 'com.samsung.tv.cobalt-app-1566'
  'TizenTube'\t 'xvvl3S1TT1.TizenTubeStandalone'
"""

SAMPLE_FREE = """               total        used        free      shared  buff/cache   available
Mem:            1782        1220          93          12         468         509
Swap:            890         741         149
"""


class ParseTests(unittest.TestCase):
    def test_topvwins(self):
        res = tv_parse.parse_topvwins(SAMPLE_TOPVWINS)
        self.assertEqual(res['display_state'], 'On')
        self.assertEqual(res['foreground_pid'], 801)
        self.assertEqual(res['foreground_title'], 'wrtjs')
        self.assertEqual(len(res['windows']), 2)

    def test_running_and_installed_and_resolve(self):
        running = tv_parse.parse_running_apps(SAMPLE_RUNNING)
        installed = tv_parse.parse_installed_apps(SAMPLE_INSTALLED)
        self.assertEqual(len(running), 10)
        self.assertEqual(tv_parse.resolve_app_id('youtube', installed, running), 'com.samsung.tv.cobalt-yt')
        self.assertEqual(tv_parse.resolve_app_id('yt', installed, running), 'com.samsung.tv.cobalt-yt')
        self.assertEqual(tv_parse.resolve_app_id('moonfin', installed, running), 'MoonfinApp.moonfin')
        self.assertEqual(tv_parse.resolve_app_id('prime', installed, running), 'org.tizen.primevideo')
        self.assertEqual(tv_parse.resolve_app_id('Prime Video', installed, running), 'org.tizen.primevideo')
        self.assertEqual(tv_parse.resolve_app_id('spotify', installed, running), 'rJeHak5zRg.Spotify')
        self.assertEqual(tv_parse.resolve_app_id('tizentube', installed, running), 'xvvl3S1TT1.TizenTubeStandalone')
        self.assertEqual(tv_parse.resolve_app_id('org.tizen.browser', installed, running), 'org.tizen.browser')
        with self.assertRaises(ValueError):
            tv_parse.resolve_app_id('nonexistentapp', installed, running)

    def test_select_background_apps(self):
        running = tv_parse.parse_running_apps(SAMPLE_RUNNING) + [
            {'app_id': 'acm-watcher', 'pid': 18299},
            {'app_id': 'com.samsung.tv.glscreensaver-launcher', 'pid': 16345},
            {'app_id': 'com.samsung.tv.spotlight-ss', 'pid': 24477},
        ]
        targets = tv_parse.select_background_apps(running, fg_pid=801, fg_appid='MoonfinApp.moonfin')
        ids = [t['app_id'] for t in targets]
        self.assertEqual(ids, ['org.tizen.netflix-app', 'com.samsung.tv.cobalt-yt', 'org.tizen.browser'])
        kept = tv_parse.select_background_apps(
            running, fg_pid=801, fg_appid='MoonfinApp.moonfin', keep=['org.tizen.netflix-app']
        )
        self.assertEqual([t['app_id'] for t in kept], ['com.samsung.tv.cobalt-yt', 'org.tizen.browser'])
        self.assertEqual(
            tv_parse.extract_appid_from_title('/usr/apps/com.samsung.tv.spotlight-ss/bin/ScreenSaverContent.dll'),
            'com.samsung.tv.spotlight-ss',
        )
        self.assertIsNone(tv_parse.extract_appid_from_title('wrtjs'))

    def test_mem_buxton_pkginfo_playback(self):
        mem = tv_parse.parse_free_mem(SAMPLE_FREE)
        self.assertEqual(mem['available_mb'], 509)
        self.assertEqual(mem['swap_used_mb'], 741)
        self.assertEqual(tv_parse.parse_buxton_value('[system] db/emp/mainsource = Int32: 0'), 0)
        self.assertEqual(tv_parse.parse_buxton_value('[system] k = String: hello'), 'hello')
        src = tv_parse.parse_source_info(
            '[system] db/emp/mainsource = Int32: 15',
            '[system] db/device-detector-service/source-activity = String: {"activity":[{"PortNum":1,"CECName":"PS5","DevType":4}]}',
        )
        self.assertEqual(src['name'], 'hdmi1')
        self.assertEqual(src['devices'][0]['name'], 'PS5')
        pkg = tv_parse.parse_pkginfo('Version: 3.1.1\nmainappid : MoonfinApp.moonfin\n')
        self.assertEqual(pkg['version'], '3.1.1')
        self.assertEqual(pkg['mainappid'], 'MoonfinApp.moonfin')

        idle = tv_parse.assess_playback('', '', 3, 'NO_MEDIA_PRESENT', 'MoonfinApp.moonfin')
        self.assertFalse(idle['playing'])
        active = tv_parse.assess_playback('107 -> /dev/video60\n109 -> /dev/snd/comprC2D10', '', 3, None, 'com.samsung.tv.cobalt-yt')
        self.assertTrue(active['playing'])
        self.assertTrue(active['decoder_active'])

    def test_key_macros_and_text(self):
        steps = tv_parse.expand_key_macro(['home', 'Down*2', 'sleep:0.5', 'ok', 'XF86Back'])
        self.assertEqual(
            steps,
            [('key', 'XF86Home'), ('key', 'Down'), ('key', 'Down'), ('sleep', 0.5), ('key', 'Return'), ('key', 'XF86Back')],
        )
        shell = tv_parse.build_key_macro_shell(steps, key_delay=0.2)
        self.assertIn('org.enlightenment.wm.Test.EventKey uint32:1 string:XF86Home', shell)
        self.assertIn('sleep 0.5', shell)
        with self.assertRaises(ValueError):
            tv_parse.expand_key_macro(['Down*100'])
        with self.assertRaises(ValueError):
            tv_parse.expand_key_macro(['sleep:abc'])
        with self.assertRaises(ValueError):
            tv_parse.expand_key_macro(['bad;key'])

        events = tv_parse.text_to_keysym_events('Hi 2!')
        self.assertEqual(events[:4], [(1, 'Shift_L'), (1, 'h'), (0, 'h'), (0, 'Shift_L')])
        self.assertIn((1, 'space'), events)
        self.assertIn((1, '2'), events)
        with self.assertRaises(ValueError):
            tv_parse.text_to_keysym_events('héllo')

    def test_youtube_deeplink(self):
        self.assertEqual(tv_parse.build_youtube_url('aqz-KE-bpKQ'), 'https://www.youtube.com/watch?v=aqz-KE-bpKQ')
        self.assertEqual(
            tv_parse.build_youtube_url('https://youtu.be/aqz-KE-bpKQ?t=42'),
            'https://www.youtube.com/watch?v=aqz-KE-bpKQ&t=42',
        )
        self.assertEqual(
            tv_parse.build_youtube_url('https://www.youtube.com/shorts/aqz-KE-bpKQ'),
            'https://www.youtube.com/watch?v=aqz-KE-bpKQ',
        )
        self.assertEqual(
            tv_parse.build_youtube_url('lofi beats', mode='search'),
            'https://www.youtube.com/tv?vq=lofi+beats',
        )
        self.assertEqual(
            tv_parse.build_youtube_url('PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI'),
            'https://www.youtube.com/tv?list=PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI',
        )
        cmd = tv_parse.build_youtube_launch_shell('https://www.youtube.com/tv?vq=lofi+beats')
        self.assertIn('launch_app com.samsung.tv.cobalt-yt PAYLOAD', cmd)
        self.assertIn('{"values":"https://www.youtube.com/tv?vq=lofi+beats"}', cmd)
        self.assertIn('app_launcher -S', cmd)
        self.assertIn('sleep 4', cmd)
        direct = tv_parse.build_youtube_launch_shell('https://www.youtube.com/tv?vq=lofi+beats', cold_retry_delay=0)
        self.assertNotIn('sleep', direct)


class ConfigAndHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = Path(self.tmp.name) / 'config.json'
        self.env = patch.dict(os.environ, {'TV_ACCESS_CONFIG': str(self.cfg_path)}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_config_mac_and_jellyfin(self):
        tv_config.save_config({
            'tv_host': '192.0.2.10',
            'tv_mac': 'aa-bb-cc-dd-ee-ff',
            'jellyfin_url': 'https://jf.example.invalid/',
        })
        self.assertEqual(self.cfg_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(tv_config.resolve_mac(), 'AA:BB:CC:DD:EE:FF')
        self.assertEqual(tv_config.resolve_jellyfin_url(), 'https://jf.example.invalid')
        with self.assertRaises(ValueError):
            tv_config.normalize_mac('not-a-mac')

    def test_magic_packet_and_upnp(self):
        pkt = tv_http.build_magic_packet('aa:bb:cc:dd:ee:ff')
        self.assertEqual(len(pkt), 102)
        self.assertEqual(pkt[:6], b'\xff' * 6)
        self.assertEqual(pkt[6:12], bytes.fromhex('aabbccddeeff'))

        vol_xml = (
            b'<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
            b'<s:Body><u:GetVolumeResponse xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
            b'<CurrentVolume>23</CurrentVolume></u:GetVolumeResponse></s:Body></s:Envelope>'
        )
        fake_resp = MagicMock()
        fake_resp.__enter__.return_value.read.return_value = vol_xml
        with patch('urllib.request.urlopen', return_value=fake_resp):
            self.assertEqual(tv_http.get_volume('192.0.2.10'), 23)


class JellyfinTests(unittest.TestCase):
    def test_timestamps(self):
        self.assertEqual(tv_jellyfin.parse_timestamp('90'), ('absolute', 90.0))
        self.assertEqual(tv_jellyfin.parse_timestamp('1:30'), ('absolute', 90.0))
        self.assertEqual(tv_jellyfin.parse_timestamp('01:02:03'), ('absolute', 3723.0))
        self.assertEqual(tv_jellyfin.parse_timestamp('+30'), ('relative', 30.0))
        self.assertEqual(tv_jellyfin.parse_timestamp('-15'), ('relative', -15.0))
        self.assertEqual(tv_jellyfin.seconds_to_ticks(12.5), 125_000_000)
        with self.assertRaises(ValueError):
            tv_jellyfin.parse_timestamp('abc')

    def test_session_and_episode_resolution(self):
        jf = tv_jellyfin.JellyfinClient('https://jf.example.invalid', token='tok', user_id='u1')
        calls = []

        def fake_req(method, path, params=None, body=None):
            calls.append((method, path, params, body))
            if path == '/Sessions':
                return [
                    {'Id': 's-web', 'Client': 'Jellyfin Web', 'DeviceName': 'Chrome', 'SupportsRemoteControl': True},
                    {'Id': 's-tv', 'Client': 'Moonfin', 'DeviceName': 'Samsung TV', 'SupportsRemoteControl': True, 'IsActive': True},
                ]
            if path == '/Users/u1/Items':
                return {'Items': [{'Id': 'series1', 'Name': 'Demo Drama', 'Type': 'Series'}]}
            if path == '/Shows/series1/Episodes':
                return {'Items': [{'Id': 'ep1', 'Name': 'Pilot', 'SeriesName': 'Demo Drama', 'ParentIndexNumber': 1, 'IndexNumber': 1}]}
            return None

        jf._request = fake_req
        sess = jf.find_moonfin_session()
        self.assertEqual(sess['Id'], 's-tv')
        ep = jf.resolve_playable_item('Demo Drama', season=1, episode=1)
        self.assertEqual(ep['Id'], 'ep1')
        jf.play_items('s-tv', ['ep1'], start_ticks=0, audio_index=1, subtitle_index=2)
        self.assertEqual(calls[-1][1], '/Sessions/s-tv/Playing')
        self.assertEqual(calls[-1][2]['ItemIds'], 'ep1')
        self.assertEqual(calls[-1][2]['SubtitleStreamIndex'], 2)


class SessionAndSignTests(unittest.TestCase):
    def test_session_state_roundtrip_and_exec_framing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'XDG_CACHE_HOME': tmp}):
                info = {
                    'host': '192.0.2.10',
                    'port': 23456,
                    'key': b'\x11' * 32,
                    'key_hex': ('11' * 32),
                    'dir': '/tmp/d',
                    'idle': 900,
                    'started': 12345,
                }
                tv_session.save_session('192.0.2.10', info)
                path = tv_session.session_state_path('192.0.2.10')
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                loaded = tv_session.load_session('192.0.2.10')
                self.assertEqual(loaded['port'], 23456)
                self.assertEqual(loaded['key'], b'\x11' * 32)

                # Mock EXEC response frame
                fake_conn = MagicMock()
                sent = bytearray()
                fake_conn.write.side_effect = sent.extend
                payload = b'TSR1' + struct.pack('<iIIII', 0, 3, 0, 0, 0) + b'ok\n'
                pos = [0]
                def fake_read(n):
                    chunk = payload[pos[0]:pos[0] + n]
                    pos[0] += len(chunk)
                    return chunk
                fake_conn.read.side_effect = fake_read

                with patch('tv_session.exclusive', contextlib.nullcontext), \
                     patch('tv_session._connect_session_unlocked', return_value=(fake_conn, loaded)):
                    code, out, err, flags = tv_session.execute('192.0.2.10', 'echo ok', timeout=10)
                self.assertEqual((code, out, err, flags), (0, b'ok\n', b'', 0))
                self.assertTrue(bytes(sent).startswith(b'\x11' * 32 + b'EXEC'))

                # Non-root UID must be rejected
                bad_payload = b'TSR1' + struct.pack('<iIIII', 0, 0, 0, 0, 5001)
                pos[0] = 0
                fake_conn.read.side_effect = lambda n: bad_payload[:n]
                with patch('tv_session.exclusive', contextlib.nullcontext), \
                     patch('tv_session._connect_session_unlocked', return_value=(fake_conn, loaded)), \
                     self.assertRaises(SDBError):
                    tv_session.execute('192.0.2.10', 'id', timeout=10)

    @unittest.skipUnless(shutil.which('openssl'), 'OpenSSL required for signing test')
    def test_tizen_sign_and_moonfin_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            key = td / 'k.pem'
            cert = td / 'c.pem'
            p12 = td / 'cert.p12'
            pw = 'test-pass-123'
            subprocess.run(
                ['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                 '-keyout', str(key), '-out', str(cert), '-days', '1', '-subj', '/CN=TestCert'],
                check=True, capture_output=True,
            )
            subprocess.run(
                ['openssl', 'pkcs12', '-export', '-inkey', str(key), '-in', str(cert),
                 '-out', str(p12), '-passout', f'pass:{pw}'],
                check=True, capture_output=True,
            )
            raw_wgt = td / 'Moonfin_Tizen_Regular_v3.1.1.wgt'
            config_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<widget xmlns="http://www.w3.org/ns/widgets" xmlns:tizen="http://tizen.org/ns/widgets" version="3.1.1">'
                '<tizen:application id="MoonfinApp.moonfin" package="MoonfinApp" required_version="3.0"/>'
                '</widget>'
            )
            with zipfile.ZipFile(raw_wgt, 'w') as zf:
                zf.writestr('config.xml', config_xml)
                zf.writestr('index.html', '<html>ok</html>')
                zf.writestr('author-signature.xml', 'stale')
            signed = td / 'signed.wgt'
            tizen_sign.sign_archive(raw_wgt, signed, p12, p12, pw, pw)
            with zipfile.ZipFile(signed, 'r') as zf:
                names = set(zf.namelist())
                self.assertIn('author-signature.xml', names)
                self.assertIn('signature1.xml', names)
                self.assertIn('<SignatureValue>', zf.read('author-signature.xml').decode())
                self.assertIn('author-signature.xml', zf.read('signature1.xml').decode())

            meta = tv_moonfin.verify_wgt_archive(signed)
            self.assertEqual(meta['version'], '3.1.1')
            self.assertEqual(meta['package'], 'MoonfinApp')

            # Build a fake tar.gz backup for pull_fn
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode='w:gz') as tf:
                ti = tarfile.TarInfo('opt/usr/home/owner/apps_rw/MoonfinApp/data/Local Storage/leveldb/CURRENT')
                ti.size = 4
                tf.addfile(ti, io.BytesIO(b'M1\n\n'))
            backup_bytes = buf.getvalue()

            ver_state = {'ver': '2.9.0'}
            pushed = []

            def fake_run(cmd, timeout=45):
                if 'enlightenment_info -topvwins' in cmd:
                    return 0, 'Display State: On\n  5 0x1 1 443 1920 1080 0 0 0 O 24 0 0 0 1 V 1 DV 0 csfs.dll\n===APPS===\n  com.samsung.tv.csfs (443)\n', ''
                if 'pkginfo --pkg MoonfinApp' in cmd:
                    return 0, f'Version: {ver_state["ver"]}\nmainappid : MoonfinApp.moonfin\n', ''
                if 'pkgcmd -i' in cmd:
                    ver_state['ver'] = '3.1.1'
                    return 0, '__return_cb key[end] val[ok]\n', ''
                if 'Local Storage/leveldb' in cmd:
                    return 0, 'CURRENT\n000005.ldb\n', ''
                return 0, '', ''

            res = tv_moonfin.perform_upgrade(
                run_fn=fake_run,
                pull_fn=lambda p, timeout=60: backup_bytes,
                push_fn=lambda data, path, mode=0o644, timeout=120: pushed.append((path, len(data))),
                author_p12=p12,
                distributor_p12=p12,
                author_password=pw,
                wgt_file=raw_wgt,
                backup_dir=td / 'backups',
            )
            self.assertTrue(res['upgraded'])
            self.assertEqual(res['before_version'], '2.9.0')
            self.assertEqual(res['after_version'], '3.1.1')
            self.assertTrue(res['leveldb_preserved'])
            self.assertTrue(Path(res['backup_path']).is_file())
            self.assertEqual(len(pushed), 1)


class CliIntegrationTests(unittest.TestCase):
    def _run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tv_cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_status_json_on_and_off(self):
        status_blob = (
            SAMPLE_TOPVWINS
            + '\n===SECTION:APPS===\n' + SAMPLE_RUNNING
            + '\n===SECTION:MEM===\n' + SAMPLE_FREE
            + '\n===SECTION:SOURCE===\n[system] db/emp/mainsource = Int32: 0'
            + '\n===SECTION:ACTIVITY===\n'
            + '\n===SECTION:MEDIACTRL===\n[system] n = String: x\n[system] p = Int32: 3'
            + '\n===SECTION:PCM===\n'
            + '\n===SECTION:FGFDS===\n107 -> /dev/video60\n'
        )
        with patch('tv_http.get_device_info', return_value={'device': {'PowerState': 'on', 'modelName': 'TESTTV'}}), \
             patch('tv_http.get_volume', return_value=18), \
             patch('tv_http.get_mute', return_value=False), \
             patch('tv_http.get_transport_state', return_value='NO_MEDIA_PRESENT'), \
             patch('tv_session.execute', return_value=(0, status_blob.encode(), b'', 0)):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'status'])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data['power'], 'on')
        self.assertEqual(data['foreground_app'], 'MoonfinApp.moonfin')
        self.assertEqual(data['volume'], 18)
        self.assertTrue(data['playing'])

        # --if-idle refuses launch when playing!
        with patch('tv_http.get_device_info', return_value={'device': {'PowerState': 'on'}}), \
             patch('tv_http.get_volume', return_value=18), \
             patch('tv_http.get_mute', return_value=False), \
             patch('tv_http.get_transport_state', return_value='NO_MEDIA_PRESENT'), \
             patch('tv_session.execute', return_value=(0, status_blob.encode(), b'', 0)):
            code, _, err = self._run_cli(['--tv', '192.0.2.10', '--if-idle', 'launch', 'youtube'])
        self.assertEqual(code, 2)
        self.assertIn('Refusing action (--if-idle)', err)

        # TV off returns cleanly without SDB call
        with patch('tv_http.get_device_info', return_value=None), \
             patch('tv_session.execute') as exec_mock:
            code, out, _ = self._run_cli(['--tv', '192.0.2.10', '--json', 'status'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['power'], 'off')
        exec_mock.assert_not_called()

    def test_volume_fallback_and_mute_idempotent(self):
        # UPnP SetVolume works after short propagation delay -> no key fallback
        vols_upnp = iter([27, 27, 28])
        with patch('tv_http.get_volume', side_effect=lambda *a, **kw: next(vols_upnp)), \
             patch('tv_http.set_volume_upnp', return_value=None), \
             patch('tv_session.execute') as exec_mock, \
             patch('time.sleep'):
            code, out, err = self._run_cli(['volume', '+1', '--tv', '192.0.2.10', '--json'])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data['method'], 'upnp')
        self.assertEqual(data['volume'], 28)
        exec_mock.assert_not_called()

        # UPnP SetVolume ignored across all polls -> falls back to key steps
        vols = iter([18, 18, 18, 18, 20])
        with patch('tv_http.get_volume', side_effect=lambda *a, **kw: next(vols)), \
             patch('tv_http.set_volume_upnp', return_value=None), \
             patch('tv_session.execute', return_value=(0, b'ok\n', b'', 0)) as exec_mock, \
             patch('time.sleep'):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'volume', '+2'])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data['method'], 'keys')
        self.assertEqual(data['volume'], 20)
        self.assertEqual(exec_mock.call_args[0][1].count('XF86AudioRaiseVolume'), 4)  # 2 down + 2 up

        # Already muted -> mute on is a no-op
        with patch('tv_http.get_mute', return_value=True), \
             patch('tv_session.execute') as exec_mock:
            code, out, _ = self._run_cli(['mute', 'on', '--tv', '192.0.2.10', '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['method'], 'noop')
        exec_mock.assert_not_called()

        # Mute on prefers XF86AudioMute key and polls until GetMute flips
        mutes = iter([False, False, True])
        with patch('tv_http.get_mute', side_effect=lambda *a, **kw: next(mutes)), \
             patch('tv_http.set_mute_upnp') as upnp_mute, \
             patch('tv_session.execute', return_value=(0, b'ok\n', b'', 0)) as exec_mock, \
             patch('time.sleep'):
            code, out, err = self._run_cli(['mute', 'on', '--tv', '192.0.2.10', '--json'])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data['method'], 'key')
        self.assertTrue(data['mute'])
        upnp_mute.assert_not_called()
        self.assertIn('XF86AudioMute', exec_mock.call_args[0][1])

    def test_trailing_flags_and_html_unescape(self):
        # Trailing --json works, config set --tv stays with config subcommand, moonfin trailing auth flags hoist
        self.assertEqual(
            tv_cli._normalize_argv(['status', '--json', '--tv', '192.0.2.10']),
            ['--json', '--tv', '192.0.2.10', 'status'],
        )
        self.assertEqual(
            tv_cli._normalize_argv(['config', 'set', '--tv', '192.0.2.10', '--json']),
            ['--json', 'config', 'set', '--tv', '192.0.2.10'],
        )
        self.assertEqual(
            tv_cli._normalize_argv(['moonfin', 'status', '--user', 'alice', '--api-key', 'tok', '--json']),
            ['--json', 'moonfin', '--user', 'alice', '--api-key', 'tok', 'status'],
        )
        # HTML-escaped TV name unescaped in status JSON
        with patch('tv_http.get_device_info', return_value={'device': {'PowerState': 'off', 'name': '77&quot; OLED'}}):
            code, out, err = self._run_cli(['status', '--json', '--tv', '192.0.2.10'])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['name'], '77" OLED')

    def test_close_bg_youtube_text_power_and_moonfin_play(self):
        # close-bg --dry-run and real close
        inspect_out = (SAMPLE_TOPVWINS + '\n===APPS===\n' + SAMPLE_RUNNING + '\n===MEM===\n' + SAMPLE_FREE).encode()
        after_mem = SAMPLE_FREE.replace('509', '680').encode()
        with patch('tv_session.execute', side_effect=[(0, inspect_out, b'', 0), (0, after_mem, b'', 0)]):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'close-bg'])
        self.assertEqual(code, 0, err)
        d = json.loads(out)
        self.assertEqual(d['closed'], ['org.tizen.netflix-app', 'com.samsung.tv.cobalt-yt', 'org.tizen.browser'])
        self.assertEqual(d['available_mb_before'], 509)
        self.assertEqual(d['available_mb_after'], 680)

        # youtube search
        with patch('tv_session.execute', return_value=(0, b'... successfully launched\n', b'', 0)) as ex:
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'youtube', 'search', 'lofi', 'beats'])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['url'], 'https://www.youtube.com/tv?vq=lofi+beats')
        self.assertIn('launch_app com.samsung.tv.cobalt-yt PAYLOAD', ex.call_args[0][1])

        # text input with clear + submit
        with patch('tv_session.execute', return_value=(0, b'ok\n', b'', 0)) as ex:
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'text', 'Ab', '--clear', '2', '--submit'])
        self.assertEqual(code, 0, err)
        script = ex.call_args[0][1]
        self.assertEqual(script.count('string:BackSpace'), 4)
        self.assertIn('string:Shift_L', script)
        self.assertIn('string:Return', script)

        # power on via WoL when TV is off -> transient standby -> on
        # Must NOT send XF86PowerOff when WoL reaches 'on' on its own.
        states = iter([
            None,
            {'device': {'PowerState': 'standby'}},
            {'device': {'PowerState': 'on'}},
        ])
        with patch('tv_http.get_device_info', side_effect=lambda *a, **kw: next(states)), \
             patch('tv_http.send_wol', return_value=6) as wol, \
             patch('tv_http.wait_for_tcp', return_value=True), \
             patch('tv_session.execute', return_value=(0, b'ok\n', b'', 0)) as ex, \
             patch('time.sleep'):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'power', 'on', '--mac', 'aa:bb:cc:dd:ee:ff'])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {'power': 'on', 'wol_sent': True})
        wol.assert_called_once()
        ex.assert_not_called()

        # power off polls until PowerState transitions from on -> standby
        off_states = iter([
            {'device': {'PowerState': 'on'}},
            {'device': {'PowerState': 'on'}},
            {'device': {'PowerState': 'standby'}},
        ])
        with patch('tv_http.get_device_info', side_effect=lambda *a, **kw: next(off_states)), \
             patch('tv_session.execute', return_value=(0, b'ok\n', b'', 0)), \
             patch('time.sleep'):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'power', 'off'])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {'before': 'on', 'power': 'standby'})

        # mute off retries XF86AudioMute once if the first press is dropped
        mute_states = iter([True] + [True] * 6 + [False])
        with patch('tv_http.get_mute', side_effect=lambda *a, **kw: next(mute_states)), \
             patch('tv_session.execute', return_value=(0, b'ok\n', b'', 0)) as ex, \
             patch('time.sleep'):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'mute', 'off'])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {'before': True, 'mute': False, 'method': 'key'})
        self.assertEqual(ex.call_count, 2)

        # bixby context client is classified as a protected system app
        self.assertTrue(tv_parse.is_protected_system_app('com.samsung.tv.bixby-context-client'))

        # moonfin play with --season --episode --pause also foregrounds Moonfin
        fake_jf = MagicMock()
        fake_jf.resolve_playable_item.return_value = {
            'Id': 'ep99', 'Name': 'Episode 1', 'SeriesName': 'Show X', 'ParentIndexNumber': 1, 'IndexNumber': 1,
        }
        fake_jf.find_moonfin_session.side_effect = [
            {'Id': 'sess-1', 'Client': 'Moonfin', 'DeviceName': 'TV', 'SupportsRemoteControl': True},
            {'Id': 'sess-1', 'NowPlayingItem': {'Id': 'ep99'}},
        ]
        with patch('tv_cli._build_jellyfin_client', return_value=fake_jf), \
             patch('tv_session.execute', return_value=(0, b'launched\n', b'', 0)) as ex, \
             patch('time.sleep'):
            code, out, err = self._run_cli([
                '--tv', '192.0.2.10', '--json', 'moonfin', 'play', 'Show', 'X',
                '--season', '1', '--episode', '1', '--pause',
            ])
        self.assertEqual(code, 0, err)
        res = json.loads(out)
        self.assertTrue(res['paused'])
        ex.assert_called_once()
        self.assertIn('app_launcher -s MoonfinApp.moonfin', ex.call_args[0][1])
        fake_jf.play_items.assert_called_once()
        fake_jf.send_playstate.assert_called_once_with('sess-1', 'Pause')

        # moonfin status idle plain output has no trailing whitespace
        fake_jf_idle = MagicMock()
        fake_jf_idle.find_moonfin_session.return_value = {
            'Id': 'sess-1', 'Client': 'Moonfin', 'DeviceName': 'TV', 'SupportsRemoteControl': True,
        }
        with patch('tv_cli._build_jellyfin_client', return_value=fake_jf_idle):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', 'moonfin', 'status'])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, 'Moonfin (TV): idle\n')

        # update-moonfin --check
        with patch('tv_moonfin.fetch_release', return_value={
                'repo': 'Moonfin-Client/Smart-TV', 'tag': '3.1.1', 'version': '3.1.1',
                'asset_name': 'Moonfin_Tizen_Regular_v3.1.1.wgt', 'asset_url': 'https://example.invalid/m.wgt',
                'asset_size': 123, 'sha256': None,
             }), \
             patch('tv_session.execute', return_value=(0, b'Version: 2.9.0\nmainappid : MoonfinApp.moonfin\n', b'', 0)):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'update-moonfin', '--check'])
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)['update_available'])

    def test_playback_pause_vs_playing_and_alsa_false_positives(self):
        fds = '241 -> /dev/snd/comprC2D1\n246 -> /dev/video10\n'
        act_t1 = (
            'PROC_CPU 13916\n'
            '/proc/801/task/4843/status OmxAudioThread 100\n'
            '/proc/801/task/4844/status omxaudiodec-omx 200\n'
            '/proc/801/task/4845/status omx_outbuffer 300\n'
            '/proc/801/task/4848/status render_thread-o 400\n'
        )
        act_t2_playing = (
            'PROC_CPU 14199\n'
            '/proc/801/task/4843/status OmxAudioThread 125\n'
            '/proc/801/task/4844/status omxaudiodec-omx 218\n'
            '/proc/801/task/4845/status omx_outbuffer 314\n'
            '/proc/801/task/4848/status render_thread-o 414\n'
        )
        act_t2_paused = (
            'PROC_CPU 13918\n'
            '/proc/801/task/4843/status OmxAudioThread 101\n'
            '/proc/801/task/4844/status omxaudiodec-omx 200\n'
            '/proc/801/task/4845/status omx_outbuffer 300\n'
            '/proc/801/task/4848/status render_thread-o 400\n'
        )

        playing = tv_parse.assess_playback(
            fg_fds_text=fds, fg_act1_text=act_t1, fg_act2_text=act_t2_playing, fg_appid='MoonfinApp.moonfin'
        )
        self.assertTrue(playing['playing'])
        self.assertEqual(playing['state'], 'playing')
        self.assertFalse(playing['paused'])
        self.assertTrue(playing['decoder_open'])
        self.assertTrue(playing['decoder_active'])
        self.assertIn('decoder_rendering', playing['signals'])

        paused = tv_parse.assess_playback(
            fg_fds_text=fds, fg_act1_text=act_t1, fg_act2_text=act_t2_paused, fg_appid='MoonfinApp.moonfin'
        )
        self.assertFalse(paused['playing'])
        self.assertEqual(paused['state'], 'paused')
        self.assertTrue(paused['paused'])
        self.assertTrue(paused['decoder_open'])
        self.assertFalse(paused['decoder_active'])
        self.assertIn('decoder_paused', paused['signals'])

        # Non-OMX player fallback uses PROC_CPU delta
        non_omx_paused = tv_parse.assess_playback(
            fg_fds_text=fds, fg_act1_text='PROC_CPU 1000\n', fg_act2_text='PROC_CPU 1002\n'
        )
        self.assertFalse(non_omx_paused['playing'])
        self.assertTrue(non_omx_paused['paused'])
        non_omx_playing = tv_parse.assess_playback(
            fg_fds_text=fds, fg_act1_text='PROC_CPU 1000\n', fg_act2_text='PROC_CPU 1025\n'
        )
        self.assertTrue(non_omx_playing['playing'])

        # Home screen / UI sound / draining ALSA PCM alone must NOT mark playing=True
        home_ui = tv_parse.assess_playback(
            fg_fds_text='',
            pcm_status_text='/proc/asound/card0/pcm0p/sub0/status:state: RUNNING\n',
            fg_appid='com.samsung.tv.csfs',
        )
        self.assertFalse(home_ui['playing'])
        self.assertEqual(home_ui['state'], 'idle')
        self.assertIn('alsa_pcm_running', home_ui['signals'])

        # Effect PCMs and capture devices are filtered out of signals completely
        effect_pcm = tv_parse.assess_playback(
            pcm_status_text=(
                '/proc/asound/card0/pcm2p/sub0/status:state: RUNNING\n'
                '/proc/asound/card0/pcm8p/sub0/status:state: RUNNING\n'
                '/proc/asound/card3/pcm0p/sub0/status:state: RUNNING\n'
                '/proc/asound/card2/pcm12c/sub0/status:state: RUNNING\n'
            )
        )
        self.assertFalse(effect_pcm['playing'])
        self.assertEqual(effect_pcm['signals'], [])

        # PulseAudio uncorked media stream -> playing=True; corked preload -> playing=False
        pulse_corked = tv_parse.assess_playback(pulse_text='yes|media|31279\n')
        self.assertFalse(pulse_corked['playing'])
        pulse_active = tv_parse.assess_playback(pulse_text='no|media|999\n')
        self.assertTrue(pulse_active['playing'])
        self.assertIn('pulse_media_playing', pulse_active['signals'])

        # Stale media-controller server not running -> ignored
        stale_mc = tv_parse.assess_playback(
            media_ctrl_state=1,
            media_ctrl_server='rJeHak5zRg.Spotify',
            running_app_ids={'com.samsung.tv.csfs'},
        )
        self.assertFalse(stale_mc['playing'])
        live_mc = tv_parse.assess_playback(
            media_ctrl_state=1,
            media_ctrl_server='rJeHak5zRg.Spotify',
            running_app_ids={'com.samsung.tv.csfs', 'rJeHak5zRg.Spotify'},
        )
        self.assertTrue(live_mc['playing'])

    def test_preload_detection_apps_and_close_bg(self):
        # Real Tizen AUL base64 bundle tokens from QE77S90C
        browser_preload_cmd = (
            '/opt/usr/apps/org.tizen.browser/bin/browser `zaybxcwdveuftgsh` '
            'Preloading IAAAAAEEAAALAAAAUHJlbG9hZGluZwAFAAAAdHJ1ZQA= '
            '__K_CONTEXT_MGR_INTERNAL_LAUNCH_TYPE '
            'PgAAAAEEAAAlAAAAX19LX0NPTlRFWFRfTUdSX0lOVEVSTkFMX0xBVU5DSF9UWVBFAAkAAAByZWNvdmVyeQA= '
            '__AUL_CALLER_APPID__ MwAAAAEEAAAVAAAAX19BVUxfQ0FMTEVSX0FQUElEX18ADgAAAHR2Y3R4LW1hbmFnZXIA'
        )
        netflix_preload_cmd = (
            '/opt/usr/apps/org.tizen.netflix-app/bin/netflix-app `zaybxcwdveuftgsh` '
            'http://samsung.com/appcontrol/data/launch_mode '
            'UwAAAAEEAAAvAAAAaHR0cDovL3NhbXN1bmcuY29tL2FwcGNvbnRyb2wvZGF0YS9sYXVuY2hfbW9kZQAUAAAAYmFja2dyb3VuZEF0U3RhcnR1cAA= '
            '__APPFW_LAUNCH_TYPE_IDENTIFIER__ NAAAAAEEAAAhAAAAX19BUFBGV19MQVVOQ0hfVFlQRV9JREVOVElGSUVSX18AAwAAAGJnAA=='
        )
        decoded = tv_parse.decode_aul_cmdline(browser_preload_cmd)
        self.assertEqual(decoded['Preloading'], 'true')
        self.assertEqual(decoded['__K_CONTEXT_MGR_INTERNAL_LAUNCH_TYPE'], 'recovery')
        self.assertEqual(decoded['__AUL_CALLER_APPID__'], 'tvctx-manager')

        # Windowless preload PIDs are tagged preload=True; once they have a window -> preload=False
        self.assertTrue(tv_parse.is_preload_process(browser_preload_cmd, has_window=False))
        self.assertTrue(tv_parse.is_preload_process(netflix_preload_cmd, has_window=False))
        self.assertFalse(tv_parse.is_preload_process(browser_preload_cmd, has_window=True))
        self.assertFalse(tv_parse.is_preload_process('/opt/usr/apps/MoonfinApp/bin/MoonfinApp.moonfin', has_window=False))

        # tv apps --running tags preload apps in JSON and human output
        running_top = (
            'Display State: On\n'
            '  5 0x0226f468     28    443   1920  1080      0      0    0   O   24 1 0 0 1 V 1 DV 0 /usr/apps/com.samsung.tv.csfs/bin/csfs.dll\n'
            '  9 0x022c2ae0    405    801   1920  1080      0      0    0   X   24 -1 2 1 1 V 0 NO 0 wrtjs\n'
        )
        cmdlines_sec = f'4573\t{browser_preload_cmd}\n6358\t{netflix_preload_cmd}\n801\t/opt/usr/apps/MoonfinApp/bin/MoonfinApp.moonfin\n'
        apps_payload = (
            running_top
            + '\n===SECTION:APPS===\n' + SAMPLE_RUNNING
            + '\n===SECTION:CMDLINES===\n' + cmdlines_sec
        ).encode()
        with patch('tv_session.execute', return_value=(0, apps_payload, b'', 0)):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', 'apps', '--running', '--json'])
        self.assertEqual(code, 0, err)
        rows = {r['app_id']: r for r in json.loads(out)}
        self.assertTrue(rows['org.tizen.browser']['preload'])
        self.assertTrue(rows['org.tizen.netflix-app']['preload'])
        self.assertFalse(rows['MoonfinApp.moonfin']['preload'])

        with patch('tv_session.execute', return_value=(0, apps_payload, b'', 0)):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', 'apps', '--running'])
        self.assertEqual(code, 0, err)
        self.assertIn('org.tizen.browser', out)
        self.assertIn('[preload]', out)

        # tv close-bg skips preload apps by default and closes only non-preload background user apps
        close_bg_inspect = (
            running_top
            + '\n===APPS===\n' + SAMPLE_RUNNING
            + '\n===CMDLINES===\n' + cmdlines_sec
            + '\n===MEM===\n' + SAMPLE_FREE
        ).encode()
        with patch('tv_session.execute', side_effect=[(0, close_bg_inspect, b'', 0), (0, SAMPLE_FREE.encode(), b'', 0)]):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'close-bg'])
        self.assertEqual(code, 0, err)
        res = json.loads(out)
        self.assertEqual(res['closed'], ['com.samsung.tv.cobalt-yt', 'MoonfinApp.moonfin'])
        self.assertEqual(res['skipped_preload'], ['org.tizen.netflix-app', 'org.tizen.browser'])

        # --include-preload opts into closing preload apps too
        with patch('tv_session.execute', side_effect=[(0, close_bg_inspect, b'', 0), (0, SAMPLE_FREE.encode(), b'', 0)]):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'close-bg', '--include-preload'])
        self.assertEqual(code, 0, err)
        res_inc = json.loads(out)
        self.assertIn('org.tizen.browser', res_inc['closed'])
        self.assertIn('org.tizen.netflix-app', res_inc['closed'])
        self.assertEqual(res_inc['skipped_preload'], [])

    def test_shot_blank_drm_warnings_and_ocr_empty(self):
        import hashlib as _hl
        import zlib as _zl
        # Build a 20x20 all-transparent RGBA PNG (matching Moonfin DRM compositor capture)
        w, h = 20, 20
        raw = b''.join(b'\x00' + b'\x00' * (w * 4) for _ in range(h))
        def _chunk(kind, data):
            return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', _zl.crc32(kind + data))
        blank_png = (
            b'\x89PNG\r\n\x1a\n'
            + _chunk(b'IHDR', struct.pack('>2I5B', w, h, 8, 6, 0, 0, 0))
            + _chunk(b'IDAT', _zl.compress(raw))
            + _chunk(b'IEND', b'')
        )
        meta = f'{len(blank_png)} {_hl.sha256(blank_png).hexdigest()}\n'.encode()

        with tempfile.TemporaryDirectory() as tmp:
            out_png = str(Path(tmp) / 'drm.png')
            with patch('tv_session.execute', side_effect=[(0, meta, b'', 0), (0, b'', b'', 0)]), \
                 patch('tv_session.pull_file', return_value=blank_png), \
                 patch('tv_cli._run_ocr', return_value=''):
                code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'shot', out_png, '--full', '--ocr'])
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            self.assertTrue(data['blank_frame'])
            self.assertEqual(data['blank_reason'], 'transparent')
            self.assertTrue(data['ocr_empty'])
            self.assertIn('protected DRM', data['warning'])
            self.assertTrue(any('OCR found no text' in w_msg for w_msg in data['warnings']))

            # Human output warns on stderr and keeps path clean on stdout
            with patch('tv_session.execute', side_effect=[(0, meta, b'', 0), (0, b'', b'', 0)]), \
                 patch('tv_session.pull_file', return_value=blank_png), \
                 patch('tv_cli._run_ocr', return_value=''):
                code, out, err = self._run_cli(['--tv', '192.0.2.10', 'shot', out_png, '--full', '--ocr'])
            self.assertEqual(code, 0)
            self.assertEqual(out.strip(), out_png)
            self.assertIn('tv shot: warning:', err)
            self.assertIn('protected DRM', err)
            self.assertIn('OCR found no text', err)

    def test_session_stop_clean_streams_and_bye_race(self):
        # Active session stop: clean JSON on stdout, zero stderr, rc 0
        with patch('tv_session.stop', return_value=True):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', 'session', 'stop'])
        self.assertEqual(code, 0)
        self.assertEqual(err, '')
        self.assertEqual(json.loads(out), {'stopped': True})

        # Already stopped: clean JSON on stdout, zero stderr, rc 0
        with patch('tv_session.stop', return_value=False):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', 'session', 'stop'])
        self.assertEqual(code, 0)
        self.assertEqual(err, '')
        self.assertEqual(json.loads(out), {'stopped': False})

        # BYE1 received before WRTE OKAY (sdbd CLSE race) still returns stopped=True
        fake_conn = MagicMock()
        fake_conn.__enter__.return_value = fake_conn
        fake_conn.buffer = bytearray(b'BYE1')
        session_info = {
            'host': '192.0.2.10', 'port': 23456, 'key': b'\x22' * 32,
            'key_hex': '22' * 32, 'dir': '/tmp/d', 'idle': 900, 'started': 1,
        }
        with patch('tv_session.exclusive', contextlib.nullcontext), \
             patch('tv_session.load_session', return_value=session_info), \
             patch('tv_session.clear_session') as clear_mock, \
             patch('tv_session.DirectSDB', return_value=fake_conn), \
             patch('tv_session.write_all', side_effect=SDBError('Stream closed before request acknowledged')):
            self.assertTrue(tv_session.stop('192.0.2.10'))
            clear_mock.assert_called_once_with('192.0.2.10')

    def test_moonfin_play_progress_only_in_human_mode(self):
        fake_jf = MagicMock()
        fake_jf.resolve_playable_item.return_value = {
            'Id': 'm1', 'Name': 'Movie 1', 'SeriesName': None, 'ParentIndexNumber': None, 'IndexNumber': None,
        }
        # First call returns None (triggers cold launch), second returns session
        fake_jf.find_moonfin_session.side_effect = [
            None,
            {'Id': 'sess-1', 'Client': 'Moonfin', 'DeviceName': 'TV', 'SupportsRemoteControl': True},
        ]
        with patch('tv_cli._build_jellyfin_client', return_value=fake_jf), \
             patch('tv_session.execute', return_value=(0, b'ok\n', b'', 0)), \
             patch('time.sleep'):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', 'moonfin', 'play', 'Movie', '1'])
        self.assertEqual(code, 0)
        self.assertIn('Moonfin playing: Movie 1', out)
        self.assertIn('launching Moonfin', err)

        # In --json mode, stderr stays completely empty
        fake_jf.find_moonfin_session.side_effect = [
            None,
            {'Id': 'sess-1', 'Client': 'Moonfin', 'DeviceName': 'TV', 'SupportsRemoteControl': True},
        ]
        with patch('tv_cli._build_jellyfin_client', return_value=fake_jf), \
             patch('tv_session.execute', return_value=(0, b'ok\n', b'', 0)), \
             patch('time.sleep'):
            code, out, err = self._run_cli(['--tv', '192.0.2.10', '--json', 'moonfin', 'play', 'Movie', '1'])
        self.assertEqual(code, 0)
        self.assertEqual(err, '')
        self.assertEqual(json.loads(out)['item_id'], 'm1')


if __name__ == '__main__':
    unittest.main()
