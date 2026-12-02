# Usage

## Developer Mode

Use the model and software version shown in About This TV, not an update check.
Known builds are in the README's compatibility list.

1. Open Smart Hub, then Apps.
2. Enter `12345` with the remote's number keys.
3. Enable Developer Mode and allow your **computer's** LAN IP.
4. If a restart is requested, check that no firmware update is pending first.
   Arrange a normal physical restart. Do not use `systemctl reboot --force`.

[Samsung's instructions](https://developer.samsung.com/smarttv/develop/getting-started/using-sdk/tv-device.html)
describe the dialog. Do not follow their recommendation to update firmware.
Changing the TV or computer's DHCP address may break access.

## Local installation

Python 3, Bash and OpenSSL are needed for root access.
ImageMagick is only needed for resized screenshots. Mono is needed to build the
cleanup helper, not to run the shipped root-access binaries.

You can use Nix without installation: `nix run .#tv-access -- 'id -u'`.
Otherwise run the wrappers directly, or install symlinks from a checkout:

```sh
export TV_HOST=192.0.2.10  # replace with your TV's address
python3 tools/tv_access/install.py --tv "$TV_HOST"
```

This writes local config and symlinks, not TV settings. Keep the checkout in place.
Existing conflicting files are refused unless you explicitly pass `--force`.
Use `--bin-dir` for a different destination or `--skill-dir` to install the skill.

Target precedence: `--tv HOST`, `TV_HOST`, then `tv_host` in
`$XDG_CONFIG_HOME/tv-access/config.json` (normally `~/.config`).
`TV_ACCESS_CONFIG` overrides that file. There is no discovery or default TV.

## Commands

```sh
tv status
tv status --shot --ocr --json
tv launch youtube
tv close netflix
tv close-bg --dry-run
tv youtube aqz-KE-bpKQ
tv youtube search "lofi beats"
tv youtube playlist PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI
tv moonfin play "Show Name" --season 1 --episode 1 --pause
tv play
tv pause
tv seek +30
tv volume +5
tv mute off
tv power on --mac AA:BB:CC:DD:EE:FF
tv input hdmi1
tv key home Down*3 sleep:0.5 ok
tv text "search query" --submit
tv shot /tmp/tv.png --ocr
tv update-moonfin --check
tv session status
tv-access --probe
tv-access --report
tv-access 'id -u'
tv-access --timeout 90 'df -h /opt'
tv-access 'head -c 65536 /dev/zero' > /tmp/bytes.bin
tv-key XF86Home Down*3 Return sleep:2
tv-shot /tmp/tv.png
tv-shot /tmp/full.png --full
```

### Fast persistent session (`tv`)

`tv` automatically starts an idle-expiring loopback root session (`SdbSession.dll`,
default idle timeout 900 s) using the same archive-root bootstrap as `tv-access`,
bringing repeated commands from ~3–4 s down to ~80–120 ms and pulling files
(screenshots, backups) in a single authenticated connection. No boot service is
installed; the TV-side process deletes its staging directory on idle expiry or
`tv session stop`. Pass `--no-session` (or `TV_NO_SESSION=1`) to fall back to
one-shot `tv-access`.

Pass `--if-idle` on visible or mutating `tv` commands to check `tv status` first
and refuse the action (exit 2) if media is actively playing. `tv status`
distinguishes active decoding (`playing: true`, `state: "playing"`,
`decoder_rendering`) from paused streams that keep `/dev/video*` or
`/dev/snd/compr*` open (`playing: false`, `state: "paused"`, `paused: true`,
`decoder_open: true`, `decoder_active: false`), and ignores transient Home/UI
ALSA sound effects when no media stream is active.

`tv apps --running` tags Smart Hub warm-preload / recovery pool processes
(windowless Tizen AUL preload/backgroundAtStartup PIDs such as `org.tizen.browser`
or `org.tizen.netflix-app`) with `[preload]` (`preload: true` in `--json`), and
`tv status` lists them separately in `preloaded_apps`. `tv close-bg` skips
preload-pool processes by default (reporting them in `skipped_preload`) so it
does not chase instant respawns; pass `--include-preload` to opt in.

`tv shot` / `tv status --shot --ocr` inspect captured PNGs for blank/protected
DRM frames (transparent, black, white, or near-uniform layers). In human mode,
warnings and empty-OCR notes print to stderr; in `--json` mode, the result
includes `blank_frame`, `blank_reason`, `visible_fraction`, `warning`,
`warnings`, and `ocr_empty`.

### Deep links and Moonfin updates

- **YouTube (Cobalt):** `tv youtube` launches `com.samsung.tv.cobalt-yt` via
  `launch_app ... PAYLOAD '{"values":"..."}'` for direct video URLs/IDs,
  playlists, and `https://www.youtube.com/tv?vq=...` searches.
- **Moonfin (Jellyfin Sessions API):** `tv moonfin` talks to a configured
  Jellyfin server (`--jellyfin-url` / `JELLYFIN_URL` / `config.json`) using
  either an API key (`JELLYFIN_API_KEY`) or username + password from
  `--password-fd` / `--password-stdin` / `JELLYFIN_PASSWORD`, and drives the TV's
  Moonfin client directly (`play`, `pause`, `resume`, `stop`, `seek`, `search`,
  `message`).
- **Moonfin in-place updates:** `tv update-moonfin --check` compares the TV's
  installed `MoonfinApp` version against GitHub Releases (`Moonfin-Client/Smart-TV`).
  Without `--check`, it verifies Moonfin is not in the foreground, backs up
  `/opt/usr/apps/MoonfinApp` and `/opt/usr/home/owner/apps_rw/MoonfinApp`
  locally, signs the official `.wgt` offline with your Tizen author/distributor
  `.p12` certificates (`--cert-dir` or `--author-p12`/`--distributor-p12`), and
  runs an in-place `pkgcmd -i -t wgt` upgrade that preserves Jellyfin login and
  settings. Passwords are supplied via `--password-fd`, `--password-stdin`,
  `TV_SIGN_PASSWORD`, or `--password-file` and are never written to `config.json`.

### Low-level `tv-access` / `tv-key` / `tv-shot`

`--probe` checks the full root path, reports the build and says whether it is
listed in `compatibility.json`. A handshake alone does not prove root. Require
`id -u` to print 0 before doing further work. `--report` runs the same probe and
prints a shareable report plus a prefilled issue link, without the TV's address.

One quoted shell command is supported, including pipes and multiline text.
There is no interactive TTY or streamed stdin. Normal setup takes about 3-4 seconds.
The command deadline defaults to 45 seconds, with `--timeout` from 1 to 300.
stdout and stderr are separate and binary-safe, capped at 1 MiB each.

The command's exit status is returned. Timeout is 124, transport failure 125,
interrupt 130. Commands can return these values themselves, so read diagnostics.
Timeout kills the process group. Detached background processes must close stdin,
stdout and stderr if they are to outlive the command.

Keys are sent 0.6 seconds apart. Screenshots capture the compositor, not protected
video, live TV or HDMI inputs. If almost all of a capture is black or transparent,
`tv-shot` still saves it but prints a warning. Resized output is 960 pixels wide.
`--full` needs no image converter.
PNGs up to 32 MiB (before resizing) are retrieved through the root channel in
512 KiB windows, without `sdb pull`. Each window is base64-encoded to stay below
the 1 MiB response cap. The complete image's size and SHA-256 must match the TV's
before it is saved or resized. Larger captures and incomplete or corrupt transfers
fail with exit code 4; channel failures keep their exit status. Temporary files
are cleaned up and an existing output is left untouched on failure. If the TV
becomes unreachable, remote cleanup is best-effort and prints a warning.

## How root works

The client stages a signed archive, bootstrap and command over SDB.
The public appinstall entry point runs Samsung's signed dotnet host.
Chris's bootstrap uses a private mount namespace and Samsung's archive launcher
to start the job as UID 0. Global account/key files are not rewritten.

A run-once guard prevents duplicate execution. The runner returns cached stdout,
stderr, status, flags and UID through a temporary loopback socket forwarded by SDB.
A fresh 32-byte key authenticates retrieval. It cannot accept new commands.
Acknowledgment removes the job, or it expires 90 seconds after completion.
Failures before the runner starts can leave their named staging directory.

On the tested TV, root/results, exact 64 KiB output, timeouts and a single-execution
counter were checked on October 9, 2026. A normal reboot changed the boot ID,
left firmware unchanged and restored SDB in about 25 seconds. Root commands then
worked without a separate re-root step. This does not cover factory reset or
every cold-power, DHCP and firmware combination.

## Troubleshooting

Check power, target address, Developer Mode and the allowed computer IP first.
Another SDB client can interfere. Inspect connections rather than killing it blindly.
Only handshake resets before a request are retried. Submitted commands are not.
After a lost result, inspect effects and only that job's staging before further writes.

If connections suddenly close early or fail with `Connection reset by peer`
(`tv-access` then prints a hint), check for a Samsung `sdb` server on your own
computer, e.g. a leftover `sdb fork-server server --only-detect-tizen` from Tizen Studio or the `sdb` CLI.
The TV's SDB service serves one client at a time. If that server is yours and
idle, `sdb kill-server` (or ending that process) restored root access for a
The Frame owner on macOS, without rebooting the TV
([#7](https://github.com/invaliddayta/samsung-tv-tools/issues/7)).

To uninstall locally, remove the symlinks and config you installed.
tv-access itself adds no TV boot service. The optional TV-local DNS service has
its own [rollback](tv-local-dns.md#disable-and-roll-back). Command side effects
are separate.

## Builds and tests

```sh
nix develop --no-write-lock-file
nix flake check --no-write-lock-file
```

The flake supports aarch64-linux and x86_64-linux. Offline tests do not contact a TV.
For non-Nix cleanup, build and verify the guard helper first:

```sh
bash tools/app_sync_guard/build.sh
(cd tools/app_sync_guard && sha256sum -c SHA256SUMS)
```

Root-access rebuilds use `tools/tv_access/build.sh --runner-only` (Mono) or
`--bootstrap-only` (.NET SDK with net6.0 support). Builds do not rewrite hash manifests.
See [binary provenance](../THIRD_PARTY.md) before replacing shipped artifacts.

The opt-in `tools/tv_access/tests/live_smoke.py --live --tv HOST` checks root,
streams, binary output, timeout and a temporary counter. It writes temporary files
and requires separate approval. No test reboots, uninstalls apps or updates firmware.
