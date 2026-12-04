# Webhooks

A webhook is only a **Wake**: a signed GitHub event makes `depot watch` poll now instead of
at the next `poll_interval`. Polling stays the fallback and GitHub the only source of
truth, so a missed, late or duplicated delivery changes nothing. Bursts are one poll.

## What Depot does

- Host config: `webhook_port = 8787` (any free local port). Off when unset. Read at
  startup, so changing it takes a daemon restart.
- Environment: `DEPOT_WEBHOOK_SECRET`, the same string as the App's webhook secret. Never
  in the config file. With the port set and no secret, webhooks stay off and the daemon
  logs why.
- The listener binds `127.0.0.1` only and checks `X-Hub-Signature-256`. Bad or missing
  signature: 401, dropped. Repos off the Watch list: ignored.
- Events that wake a poll: `issues` (labeled, unlabeled, edited, closed), `issue_comment`,
  `pull_request`, `check_suite` / `check_run` completed, `status`, `push` to the default
  branch. Everything else is acknowledged and ignored.
- A listener that cannot start (port taken) is logged and skipped; polling carries on.
- `depot check` reports the secret and whether the local port answers. The daemon records
  the listening port and the time of the last verified delivery in its host state file
  (`host.json`, key `webhook`), for `depot status` (#39) to read.

## Tailscale Funnel on platypus (WSL)

Unverified: nobody has run these steps on platypus yet. Funnel inside WSL is the first
choice; Windows-side Funnel is the fallback, and whichever is used, and why, is recorded
under "Hosting choice" below.

1. In the tailnet admin, enable HTTPS certificates and allow the `funnel` node attribute
   for platypus (Access controls, `nodeAttrs`).
2. In WSL (Ubuntu-22.04), install Tailscale and start `tailscaled`. It needs systemd in
   WSL (`[boot] systemd=true` in `/etc/wsl.conf`, then `wsl --shutdown`) or run
   `sudo tailscaled` by hand. `sudo tailscale up`.
3. Expose the listener: `sudo tailscale funnel --bg --https=443 http://127.0.0.1:8787`
   (use the `webhook_port`). Funnel serves only ports 443, 8443 and 10000. Check with
   `tailscale funnel status`; the URL is `https://platypus.<tailnet>.ts.net/`.
4. From outside the tailnet: `curl -i -X POST https://platypus.<tailnet>.ts.net/` must
   answer `401` (the listener is up and rejects the unsigned request).

Nothing else on the tailnet is exposed: Funnel forwards to the one loopback port.

If `tailscaled` or Funnel cannot run inside WSL2, run Funnel on Windows and forward into
WSL: `netsh interface portproxy add v4tov4 listenport=8787 listenaddress=127.0.0.1
connectport=8787 connectaddress=<WSL IP>`, then `tailscale funnel --bg
http://127.0.0.1:8787` in Windows. The listener binds loopback only, so this needs WSL's
localhost forwarding to reach it.

### Hosting choice

Not yet decided: record here, after trying it on platypus, WSL or Windows side and the
reason.

## GitHub App settings

App settings, General, Webhook:

- Active: on.
- Webhook URL: the Funnel URL.
- Secret: the value of `DEPOT_WEBHOOK_SECRET`.

Permissions & events, subscribe to: Issues, Issue comment, Pull request, Check suite,
Check run, Status, Push. Read access to Issues, Pull requests, Checks, Commit statuses and
Contents is what delivers these events; the App already holds what Depot's work needs, so
confirm each event is offered rather than adding write permissions.

GitHub's "Recent Deliveries" tab on the App shows each delivery's response: `202` woke a
poll, `200` was ignored, `401` failed verification.

## Checking it

1. `depot check` shows `webhook secret` and `webhook listener` ok with `depot watch`
   running.
2. Label a Ticket on the proving-ground repo; the daemon log shows `webhook: issues on
   <repo> wakes a poll` and the Ticket is claimed without waiting for `poll_interval`.
