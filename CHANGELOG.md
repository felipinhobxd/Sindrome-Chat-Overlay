# Changelog

Notable changes to Sindrome Chat Overlay. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); each released
section below is copied verbatim into the matching GitHub Release by the
build workflow, so keep one `## [x.y.z] - YYYY-MM-DD` section per version
and add the section **before** publishing the version bump.

## [Unreleased]

## [1.9.4] - 2026-12-12

### Android

- Fixed a crash when opening Settings, which prevented changing chat channels.
- Pause the floating window while the full-screen chat or Settings is open. It returns when switching to another app.
- Skip message rendering for hidden chat views.
- Corrected the accessible label for clearing the chat.
- Apply YouTube author-wide moderation in compatibility mode.

### Windows and packaging

- Use `Ctrl + Shift + F10` when another app is using the default global shortcut.
- Include the icon and notification sounds in Python installations.
- Make the native Windows tests work with virtual environments and handle reserved shortcuts.

## [1.9.3] - 2026-11-09

### Windows and OBS

- Improved Twitch connection recovery with an idle heartbeat, bounded IRC
  receive buffer and incremental UTF-8 decoding (including split emojis).
- Corrected IRCv3 tag escaping and ignored invalid remote timestamps instead
  of interrupting live chat.
- Reload BTTV, 7TV and FFZ emotes after Twitch reconnects, isolate third-party
  catalog failures and retain the last usable catalog during outages.
- Fixed BTTV, 7TV and FFZ image rendering in OBS Browser Source using an
  explicit HTTPS CDN allowlist; protected moderation against cross-platform
  message ID collisions and improved OBS rendering performance.
- Added downloadable Windows preview installers in GitHub Actions without
  replacing an official release.

### YouTube and moderation

- Prevented malformed timestamps and excessive server polling intervals from
  disrupting or stalling YouTube chat updates.
- Apply YouTube author-wide moderation events to the Windows overlay and OBS
  source, without deleting unrelated Twitch or YouTube messages.

### Android

- Improved third-party emote catalog refresh after reconnects and retained
  the previous catalog during temporary service failures.
- Updated Android versionCode and versionName for the signed release.

### Verification

- Expanded regression tests for chat transports, moderation, emotes, OBS,
  malformed metadata and provider reconnects.
- Windows tests, Android build and emulator tests, dependency audits and
  type checks run in CI. Manual verification during real Twitch/YouTube live
  streams, OBS Studio and a physical Android device is still pending in #75.


## [1.9.2] - 2026-09-08

### Desktop

- Added optional automatic Windows game profiles. Associate a game's executable
  with a built-in or custom layout; Alt+Tab preserves the game layout, closing
  the game restores the original, and automation can be paused from the tray.
- Automatic profiles keep temporary layouts out of saved settings, preserve
  chat connections and use a bounded local detector without new dependencies.
- Reduced avoidable YouTube compatibility-mode delay by honoring short server
  continuations instead of imposing a one-second minimum. Zero-delay replies
  use a 100 ms guard; official API intervals and retry backoff are preserved.
  Actual message latency still depends on YouTube and the network.

### Android

- Aligned the release version to 1.9.2 and incremented versionCode to 192.

### Tests

- Added regression coverage for profile switching, Alt+Tab, process exit and
  handle cleanup, settings persistence, and YouTube continuation timing.

## [1.9.1] - 2026-09-08

### Desktop

- Fixed the settings dialog failing to open on the published Windows build:
  the overlay injected the OBS browser-source URL into the stock settings
  dialog, which does not accept that keyword, so clicking the settings button
  or the tray entry silently did nothing whenever the OBS source was running.
  The concrete overlay now supplies its extended dialog (profiles, OBS source
  and diagnostics tabs) through a shell hook, and regression tests lock the
  dialog-constructor contract so this mismatch cannot ship again.
- Settings dialogs opened from the overlay now consistently expose the
  profiles, OBS source and diagnostics tabs regardless of how the flow was
  triggered.

### Android

- Fixed the first notification sound after app start being silent: SoundPool
  decodes samples asynchronously and play requests issued before decoding
  finished were dropped; the player now bridges that window with the same
  ToneGenerator fallback used when sample preparation fails.

### Internal

- CI: the instrumented-test job grants the runner user KVM access (udev rule
  for `/dev/kvm`), boots a `google_apis` API 30 emulator with animations
  disabled, a 10-minute boot timeout and test-report upload on failure; the
  previous setup silently fell back to software emulation and never reached
  the test phase.
- Overlay window instrumented tests proxy window mutations to the main thread
  (`runOnMainSync`), because `WindowManager.addView` requires a Looper that
  the instrumentation thread does not have.

## [1.9.0] - 2026-09-07

### Desktop

- New virtualized chat feed as the single renderer: constant memory for any
  message history, editor recycling while scrolling, and a shared OverlayShell
  core that both the floating overlay and future surfaces build on.
- Third-party emotes from BTTV, 7TV and FFZ now render next to native Twitch
  emotes, with per-provider caching and OOM-safe bitmap containment.
- Smoother scrolling and coalesced emote/badge re-renders; row-height caching
  keyed by message id.
- Hash computation moved off the UI thread for large assets.

### Android

- Third-party emote support (BTTV/7TV/FFZ) matching the desktop experience.
- Locale filtering (en, pt-rBR) for a smaller APK; R8/minified release build.
- SoundPool-based notification audio and gRPC deadlines for streaming
  stability.
- Honest unit-test configuration and centralized chat filters.

### Security hardening

- TLS hostname verification for all outbound HTTPS.
- OBS source Host-header validation (DNS-rebinding defence) with regression
  tests.
- Emote bitmap OOM containment; reserved-keyword and lint fixes across the
  Android build.

### Quality

- mypy type checking in CI (progressive config, zero issues) with regression
  tests for the settings-dialog flow.

## [1.8.9] - 2026-09-07

- Simplified YouTube setup: the main screen takes only the channel/live link
  and shows the real connection mode; the optional Data API key lives in
  Advanced settings, stays masked, and is validated without blocking the UI.
- Cleaner game-HUD chat layout: metadata stays transparent, message content
  gets a compact dark bubble, tighter spacing, and a discreet drag handle on
  the header at 0% panel opacity.
- Hardened in-app updater: background download of the exact installer with
  release-URL, size and SHA-256 verification; it always asks before running
  and never installs silently.
- Richer notification audio: six built-in sounds, independent Twitch and
  YouTube choices, previews, 0-200% volume and a global anti-spam interval.
- First release shipping the native Android app (normal chat screen plus an
  optional draggable, resizable floating overlay).

## [1.8.0] - 2026-09-05

- First version pairing the Windows overlay with the native Android app.
