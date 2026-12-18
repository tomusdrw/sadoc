# Run the Sadoc worker with Nori

The service image runs one continuous `sadoc serve` process as UID 1000. It
includes Python, Node.js, pi, Git, GitHub CLI, OpenSSL, bubblewrap, the prompts
and the sandbox extension. The model runs on a separate OpenAI-compatible
endpoint.

## Choose an image channel

Set Nori's watched image to one of these Linux amd64 references.

| Watched image | When it changes |
|---|---|
| `ghcr.io/tomusdrw/sadoc:main` | Follows the head of `main` after the Python, lint, shell, CLI and service-image checks pass. |
| `ghcr.io/tomusdrw/sadoc:latest` | Follows stable tagged releases. |
| `ghcr.io/tomusdrw/sadoc:vX.Y.Z` | Selects a specific published release. Replace `vX.Y.Z` with its tag. |

Each successful main publication also tags its tested image as
`ghcr.io/tomusdrw/sadoc:sha-<full-commit-SHA>`. Use this reference to select
a source revision. Nori deploys the digest it resolves for the watched image.

## Configure the worker

The deployment supports GitHub App authentication and needs unprivileged user
namespaces. Choose the [host recipe setup](#run-host-recipes-with-rootless-podman)
for Sadoc's PostgreSQL and Playwright verification recipes. For the default
worker with image-local tools, use a dedicated App installation. Install the App's private key and configuration
on the **Docker daemon host**. For a standard rootful Docker daemon the owner
inside the container maps to host UID 1000. With user namespace remapping,
use the host UID corresponding to container UID 1000.

```bash
sudo install -d -m 0755 /etc/sadoc
sudo install -d -o 1000 -g 1000 -m 0700 /etc/sadoc/github-app
sudo install -o 1000 -g 1000 -m 0600 /path/to/app.pem /etc/sadoc/github-app/private-key.pem
sudo install -m 0644 config.toml /etc/sadoc/config.toml
```

A minimal `config.toml` follows. Replace the owner, App ID and model ID.
`host.docker.internal` points at the Docker host in the supplied deployment
script. Bind the inference server to an address reachable from the container.
If adapting the full example, update the URLs under `[models.*]` too.

```toml
owner = "your-github-owner"

[github]
mode = "app"
app_id = 123456

[model]
model = "your-model-id"
base_url = "http://host.docker.internal:8080/v1"

[service]
window = "24/7"
timezone = "UTC"

[sandbox]
scrub_env = true
allow_containers = false
```

To limit work to local nights, use `window = "22:00-07:00"` and an IANA zone
such as `timezone = "Europe/Warsaw"`. The default is continuous availability.
Configure the App's repository permissions as described in the
[authentication guide](../README.md#github-authentication).

## Prepare the sandbox

Generate the service's seccomp profile and save it in Nori's persistent
`/config` volume. Substitute your Nori container name for `nori` if needed.

```bash
python3 deploy/seccomp.py > sadoc-seccomp.json
docker cp sadoc-seccomp.json nori:/config/sadoc-seccomp.json
```

The generator verifies a pinned copy of Docker's default filter and adds five
syscalls for unprivileged mount and process namespaces. The deploy script
also enables a fresh proc mount with `systempaths=unconfined`, drops all outer
capabilities, and sets `no-new-privileges`. On an AppArmor 4 host, install the
service-specific profile on the Docker daemon host and set
`SADOC_APPARMOR_PROFILE=sadoc-worker` in Nori's service environment.

```bash
sudo install -m 0644 deploy/sadoc-worker.apparmor /etc/apparmor.d/sadoc-worker
sudo apparmor_parser -r /etc/apparmor.d/sadoc-worker
```

## Run host recipes with rootless Podman

This mode supports disposable PostgreSQL 16 and 17 Alpine databases and the
version-matched Playwright runner, including nested packages and a browser
sharing its own test database's loopback interface. Two host services handle requests over
separate Unix sockets. A dedicated `sadoc-podman` account owns recipe
containers, networks and images. A root service signs short-lived JWTs for one
GitHub App using the host PEM. Pi receives a per-session recipe connection.
The orchestrator alone can connect to the signing and recipe control sockets.

On the Linux host, install Python 3.11+, Podman, socat, shadow's subordinate ID
helpers, ACL tools, systemd and OpenSSL. Configure Nori to manage **the
orchestration account's rootless Podman engine**. Enable `podman.socket` in
that user's systemd manager and mount its socket into Nori at
`/var/run/docker.sock`. Choose a dedicated orchestration account for a new
installation. Inside the image it maps to UID 1000 using Podman's `keep-id`;
the separate `sadoc-podman` account runs the recipe helper. Only Nori receives
the engine socket.

From a trusted checkout of the matching image revision, prepare the fixed App
key at `/etc/sadoc/github-app.pem` (root-owned, mode 0600) and install the
helpers. Reuse an existing protected App key at that path.

```bash
sudo deploy/install-host-recipes ORCHESTRATOR_USER GITHUB_APP_ID
sudo install -d -m 0755 /var/lib/sadoc-nori
sudo install -m 0644 config.toml /var/lib/sadoc-nori/config.toml
```

The installer reuses a dedicated non-login worker account and its existing
subordinate IDs, or provisions one for a fresh host. It enables linger,
installs a root-owned revision of the Python modules and enables
`sadoc-host-recipes.socket` and `sadoc-host-sign.socket`. Both sockets use
mode 0600 and belong to the orchestration account. For a protocol upgrade, drain active recipe jobs, rerun
the installer from the incoming worker revision, then roll out that worker
image. The worker checks the protocol before registering a checkout. A
mismatch at this step indicates that the host helper and worker need matching
revisions. The shared work and cache roots belong to the
orchestration user. The managed checkout directory grants the recipe worker
read/traverse access through inherited ACLs.

Keep the sample's owner, App, model and service settings. Add the following
top-level path **before any TOML table**, and replace the sample sandbox table.

```toml
workdir = "/var/lib/sadoc-shared/work"

[sandbox]
allow_network = true
scrub_env = true
allow_containers = true
container_runtime = "podman"
```

Set `SADOC_HOST_RECIPES=1` in Nori's service environment. The script mounts
the non-secret config, both sockets, and `/var/lib/sadoc-shared/{work,cache}`
at their matching container paths. The PEM stays on the host. Keep private
state, reports and the pi agent configuration under `/home/node/.sadoc`.
When migrating from a nightly installation, finish its active job and stop
its timers before pointing both installations at the same work directory.
For a rehearsal, use a separate engine account, state volume and host work
and cache directories on a staging host. Copy any baseline data with its
worker stopped.

Nori uses Docker's compatible API for image pulls and lifecycle operations.
The Docker CLI rejects `--userns=keep-id`, so put a matching Linux
`podman-remote` executable at `/config/podman-remote` inside Nori. It uses
the same Unix socket. For example, on a Linux amd64 host running Podman 6.1.4:

```bash
curl -fsSLo podman-remote.tar.gz https://github.com/containers/podman/releases/download/v6.1.4/podman-remote-static-linux_amd64.tar.gz
echo 'af1f85c22214088a0a9986b9c82b4c9b5b74eda8ecaa6c8cca82b1a63f339b4a  podman-remote.tar.gz' | sha256sum -c -
tar -xzf podman-remote.tar.gz bin/podman-remote-static-linux_amd64
docker cp bin/podman-remote-static-linux_amd64 nori:/config/podman-remote
docker exec nori /config/podman-remote --url unix:///var/run/docker.sock info --format '{{.Host.Security.Rootless}}'
```

Use the preconfigured seccomp profile in Nori's `/config` as described above.
The rootless check should print `true`. Before replacing the old service,
deployment verifies both socket owners, obtains a JWT, and opens an isolated
recipe session on a temporary checkout. It creates and cleans up a disposable
Podman network through the broker. A failed preflight leaves the running
worker in place. If a candidate fails to acquire the queue after startup,
the script restores the previous container. For a full rehearsal against saved repository recipes,
use the [recipe replay guide](recipe-replay.md).

## Create the Nori service

1. Select **Custom deployment script** and set the watched image to the
   [channel you chose](#choose-an-image-channel).
2. Paste the contents of [deploy/nori-deploy](../deploy/nori-deploy) into the
   script editor. Nori supplies the exact image digest and the service name.
   Set notification secrets, if used, in Nori's encrypted environment editor.
3. `sadoc serve` also serves a live status UI and `/healthz` endpoint on
   `[service].ui_host` / `[service].ui_port` (default `127.0.0.1:8765`).
   - **Recommended (Nori port-based publishing):** Configure a port pool on Nori
     (`--publish-ports 18000-18049` or `NORI_PUBLISH_PORT_RANGE`), enable
     **Publish HTTP port** for the Sadoc service with container port `8765` and
     **Require Nori login** checked, set `ui_host = "0.0.0.0"` in `config.toml`,
     and set `SADOC_UI_TRUST_PROXY_AUTH=1` in Nori's service environment. When
     accessing the published port via a hostname (such as MagicDNS
     `nori-local.tailnet.ts.net`) rather than an IP literal, also list that
     hostname in `SADOC_UI_ALLOWED_HOSTS` (comma-separated, no wildcards) so
     DNS-rebinding protection remains enforced. Restrict direct API access to
     Nori using one of the proxy settings below. The deploy script automatically joins
     `$NORI_PUBLISH_NETWORK`, and Nori enforces admin login on the assigned port
     while scrubbing its session cookies before forwarding to Sadoc.
   - **Live Wire on a trusted HTTP network (including Tailscale):** Leave
     `SADOC_UI_TOKEN` unset. The dashboard works with live previews disabled.
     To enable them, set `SADOC_UI_UNSAFE_LIVE=1` in Nori's service environment
     and redeploy. Anyone who can reach the dashboard through Nori can then
     read the service log, live Pi output and saved Pi timelines. Sadoc shows
     an unsafe-mode warning at the bottom of the page. Nori can still require
     its own login on the published port.
   - **Direct / external reverse proxy:** Set `ui_host = "0.0.0.0"` in
     `config.toml`, set `SADOC_UI_TOKEN` in Nori's encrypted environment editor
     and terminate TLS in front of the service
     (session cookies carry `HttpOnly; Secure; SameSite=Strict`). When behind a
     reverse proxy with `SADOC_UI_TOKEN`, also set `SADOC_UI_TRUSTED_PROXIES`
     (comma-separated proxy IPs/CIDRs, e.g. `127.0.0.1,172.17.0.0/16`) so
     `POST /api/auth` rate limiting keys on the forwarded client IP instead of
     the proxy address.
   - Set `ui = false` to run headless without a listening port.
   Deploy the service and inspect its logs. Each deployment runs a disposable
   offline pi session through the real bubblewrap sandbox before replacing the
   running worker. A host that blocks nested namespaces fails this check.
4. Inspect the queue with `docker exec SERVICE sadoc status`, substituting your
   service name. To change the default configuration, edit the host TOML and
   redeploy. To enable saving from the UI, use the editable mount below.

Nori keeps the queue, state database and reports on the named volume
`SERVICE-state` at `/home/node/.sadoc`. The default worker also stores its
disposable checkouts and tool cache there. Host recipe mode uses the shared
host work and cache directories for those two paths. Keep one service per
volume and back it up with the worker stopped.

The default configuration bind mount is read-only. The default profile mounts the App
key for the orchestrator. Host recipe mode mounts the signer socket. Pi starts
with a fresh environment and filesystem containing the current checkout,
package cache, generated model settings and image tools. Keep the worker free
of Docker and Podman engine socket mounts.

### Keep proxy authentication working across updates

Set `SADOC_UI_TRUST_PROXY_AUTH=1` and restrict which peers can act as Nori.
Without a restriction, any peer that can reach the worker can bypass Nori's login.

- If Nori gets a new bridge IP when it updates, set
  `SADOC_UI_TRUSTED_PROXY_HOST=nori-local.dns.podman.` using the unique name
  of your Nori container as resolved **inside the worker**. Only use a DNS zone
  and network aliases controlled by the operator. The worker checks the immediate
  peer on each API request. Concurrent requests share one DNS lookup. The worker
  caches results for one second, so an address change can take up to a second
  to take effect. It denies access if the lookup takes longer than one second or
  returns zero or multiple addresses in the listener's IP family.
- With a fixed address, set `SADOC_UI_TRUSTED_PROXIES` to that IP or a list of
  trusted IPs/CIDRs. Avoid trusting an entire shared bridge.

The host setting takes precedence over the IP list, even if DNS fails.
Keep the IP restriction in place during upgrades if older images may still run.
Older images ignore the host setting.

If the session expires, choose **Sign in again** to reload the page and open
Nori's login. **Untrusted proxy** means the worker rejected the connection. Check
the proxy name or IP in the service environment and redeploy after changing it.

### Enable configuration editing

On the container host, create a directory containing only a copy of the active
`config.toml`. Make the worker's mapped UID the owner of the directory and
the file, with write access to both. Set `SADOC_EDITABLE_CONFIG_DIR` to that
directory's absolute host path in the custom deployment script, before the mount
options are assembled, and redeploy with the updated script. The worker
atomically replaces `config.toml` in that directory when you save.

Remote access to **Configuration** requires `SADOC_UI_TOKEN` or
`SADOC_UI_TRUST_PROXY_AUTH=1` with a trusted proxy host or IP restriction.
After a save in **Configuration**,
click **Restart Sadoc** in the editor to load the new settings. The deployment
script pairs `SADOC_SUPERVISED_RESTART=1` with `--restart unless-stopped` so
the container restarts after Sadoc finishes its current work and exits. If you
changed the dashboard address, reconnect at the new address. For CLI inspection in this mode,
use `docker exec SERVICE sadoc --config /home/node/.sadoc/editable-config/config.toml status`.

To test a local checkout with the same offline sandbox and service startup
checks, run `deploy/check-image` from the repository root. Use
`ENGINE=podman deploy/check-image` for rootless Podman. On an AppArmor host
set `SADOC_APPARMOR_PROFILE` to the loaded profile name.
