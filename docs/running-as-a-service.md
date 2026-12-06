# Running `depot watch` as a service

Depot does not supervise itself. The OS starts `depot watch` at boot and `depot upgrade` restarts it through the same unit. Install Depot first with `uv tool install depot-factory` (the binary lands in `~/.local/bin/depot`), write the host config (`~/.config/depot/config.toml`) and run `depot check`.

Credentials are environment variables (`DEPOT_APP_ID`, `DEPOT_APP_PRIVATE_KEY_FILE` or `DEPOT_APP_PRIVATE_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`). Put them in `~/.config/depot/env`, `KEY=value` per line, mode 600.

Stopping the daemon with SIGINT lets running Tickets finish; the systemd unit below sends it. A hard kill is also safe: the next start settles orphans from GitHub.

Status: **unverified on real hosts.** These were written from the manager docs, not run on platypus or a Mac. `depot upgrade` looks for the unit name `depot-watch.service` (Linux) and the label `com.jeffrichley.depot` (macOS); keep both.

## Linux and WSL: systemd user unit

On WSL, systemd must be on: `/etc/wsl.conf` holds

```ini
[boot]
systemd=true
```

then `wsl.exe --shutdown` once. Docker must be reachable by your user.

`~/.config/systemd/user/depot-watch.service`:

```ini
[Unit]
Description=depot watch
After=network-online.target docker.service
Wants=network-online.target

[Service]
EnvironmentFile=%h/.config/depot/env
ExecStart=%h/.local/bin/depot watch
KillSignal=SIGINT
TimeoutStopSec=3600
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now depot-watch.service
loginctl enable-linger "$USER"   # start at boot, before you log in
journalctl --user -u depot-watch -f
```

`TimeoutStopSec` is how long a restart waits for running Tickets before systemd kills them.

## macOS: launchd agent

`~/Library/LaunchAgents/com.jeffrichley.depot.plist` (replace `YOU` with your user name and fill in the environment):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.jeffrichley.depot</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/YOU/.local/bin/depot</string>
    <string>watch</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/Users/YOU/.local/bin:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin</string>
    <key>DEPOT_APP_ID</key><string>...</string>
    <key>DEPOT_APP_PRIVATE_KEY_FILE</key><string>/Users/YOU/.config/depot/app.pem</string>
    <key>CLAUDE_CODE_OAUTH_TOKEN</key><string>...</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ExitTimeOut</key><integer>3600</integer>
  <key>StandardOutPath</key><string>/Users/YOU/Library/Logs/depot.log</string>
  <key>StandardErrorPath</key><string>/Users/YOU/Library/Logs/depot.log</string>
</dict>
</plist>
```

```sh
chmod 600 ~/Library/LaunchAgents/com.jeffrichley.depot.plist   # it holds secrets
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.jeffrichley.depot.plist
tail -f ~/Library/Logs/depot.log
```

launchd stops a job with SIGTERM, which does not let Tickets finish; the next start settles them as orphans.

## Upgrading

`depot upgrade [--config FILE]` runs `uv tool upgrade depot-factory`, then `depot image build`, then restarts the daemon through whichever manager has it. With neither, it prints "restart `depot watch` yourself".

## The daily image refresh

The daemon checks once a day for a newer Claude Code or Pocock plugin. If one is found it builds and smoke-checks a new `depot-sandbox` image (Claude Code version, the drill-sergeant agent guide, the plugin in the init line) in the background; new claims switch to it only after the check passes, and running Tickets finish on the image they started with. A failed build or check keeps the old image and logs, with no Escalation. Set `image_pin` in the host config to a tag from `depot image list` to stop the refresh and pin that image.

## Where run transcripts live

Each agent run's raw stream-json lines go to `<clones root>/.transcripts/<owner>/<repo>/<run_id>.jsonl`, one file per run, written line by line as the agent streams. The clones root is `$XDG_STATE_HOME/depot/clones` (default `~/.local/state/depot/clones`). Assessor runs write `<run_id>.assessor.jsonl` beside it. Only the agent's stdout stream is kept; the credential env is never written. `depot watch` prunes files older than 30 days on start. Use `jq` on a file to answer "why did the agent do X".
