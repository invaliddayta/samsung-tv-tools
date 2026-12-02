---
name: tv-access
description: Control and administer an authorized Samsung Tizen TV over direct SDB and LAN APIs (status, apps, deep links, playback, volume, power/WoL, keys, text, screenshots + OCR, Moonfin updates, root shell).
---

# TV control and root access

Read the repository's `SECURITY.md` before use. Target selection is `--tv HOST`,
`TV_HOST`, then `~/.config/tv-access/config.json` (`tv_host`).
Do not guess or scan for a TV.

## Always check before visible actions

**Never disturb someone who is watching.** Run `tv status` first. If `playing` is
`yes` (or the TV is visibly in use), do only read-only checks and ask before any
visible action (keys, launches, volume, power, app updates). Pass `--if-idle` to
refuse visible/mutating commands while playback is active.

## Fast unified CLI (`tv`)

`tv` reuses an idle-expiring loopback SDB root session (~80–120 ms/command after
~4 s cold start; no boot hook; `tv session stop` ends it immediately).

```sh
tv status
tv status --shot --ocr --json
tv apps --running
tv launch youtube
tv close netflix
tv close-bg --dry-run
tv youtube aqz-KE-bpKQ
tv youtube search "lofi beats"
tv youtube playlist PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI
tv moonfin play "Show Name" --season 1 --episode 1 --pause
tv moonfin status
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
tv exec 'id -u'
```

## Low-level one-shot tools

```sh
tv-access --probe
tv-access --report
tv-access 'id -u'
tv-access --timeout 90 'your command'
tv-key XF86Home
tv-shot /tmp/tv.png
```

## Safety rules

- Never update, downgrade or flash firmware. Reboots need separate permission.
  Do not use `systemctl reboot --force`.
- Root access is not permission to apply a cleanup profile or change settings.
- Output cap is 1 MiB per stream; default timeout 45 s (1–300 s). Timeout
  returns 124, transport failure returns 125.
- A lost result can mean the command ran. Inspect effects before retrying.
- Screenshots capture the compositor, not protected/hardware video or HDMI
  planes, and can expose account data. Keep captures private. `tv shot` flags
  blank/protected DRM frames and empty OCR results via stderr warnings and
  `blank_frame` / `warnings` / `ocr_empty` in `--json`.
- `tv status` distinguishes active decoding (`state: "playing"`) from paused
  open decoders (`state: "paused"`, `playing: false`) and ignores transient UI
  ALSA sound effects; `tv apps --running` tags warm-preload/recovery processes
  as `[preload]` and `tv close-bg` skips them by default (`--include-preload`
  opts in).
- `tv update-moonfin` upgrades in place via `pkgcmd -i -t wgt` (never
  uninstalls) after backing up `MoonfinApp` and `apps_rw/MoonfinApp` locally so
  Jellyfin login and settings stay intact.
- A connection-reset hint about `sdb kill-server` refers to the user's own
  Samsung `sdb` server. Do not stop it without asking.
- For app cleanup and interrupted applies, follow `docs/debloat.md`.
