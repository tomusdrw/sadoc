# Run the Sadoc worker with Nori

The service image runs one continuous `sadoc serve` process as UID 1000. It
includes Python, Node.js, pi, Git, GitHub CLI, OpenSSL, bubblewrap, the prompts
and the sandbox extension. The model runs on a separate OpenAI-compatible
endpoint. The GitHub release workflow publishes Linux amd64 images to
`ghcr.io/tomusdrw/sadoc:vX.Y.Z` on matching version tags, and moves
`ghcr.io/tomusdrw/sadoc:latest` on stable releases.

## Configure the worker

The deployment supports GitHub App authentication. Use a dedicated App
installation and a Docker host that allows
unprivileged user namespaces. Install the App's private key and configuration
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

## Create the Nori service

1. Select **Custom deployment script**. Set the watched image to the published
   release tag or to `ghcr.io/tomusdrw/sadoc:latest` to follow stable releases.
2. Paste the contents of [deploy/nori-deploy](../deploy/nori-deploy) into the
   script editor. Nori supplies the exact image digest and the service name.
   Set notification secrets, if used, in Nori's encrypted environment editor.
3. `sadoc serve` also serves a live status UI and `/healthz` endpoint on
   `[service].ui_host` / `[service].ui_port` (default `127.0.0.1:8765`). Set
   `ui_host = "0.0.0.0"` in `config.toml` if you publish the port from the
   container, or set `ui = false` to run headless without a listening port.
   Deploy the service and inspect its logs. Each deployment runs a disposable
   offline pi session through the real bubblewrap sandbox before replacing the
   running worker. A host that blocks nested namespaces fails this check.
4. Inspect the queue with `docker exec SERVICE sadoc status`, substituting your
   service name. To change the configuration, edit the host TOML and redeploy.

Nori keeps the queue, state database, disposable checkouts and tool caches on
the named volume `SERVICE-state` at `/home/node/.sadoc`. Keep one service per
volume and back up the volume with the worker stopped. Configuration and the
App key are separate read-only bind mounts. The private key stays in the
orchestrator. Pi starts with a fresh environment and filesystem that expose
the current checkout, package cache, generated model settings and image
tools. The image supports verification recipes using the tools installed in
the image or its cache. Nested container recipes require the native Sadoc
installation. Keep the worker free of Docker socket mounts.

To test a local checkout with the same offline sandbox and service startup
checks, run `deploy/check-image` from the repository root. Use
`ENGINE=podman deploy/check-image` for rootless Podman. On an AppArmor host
set `SADOC_APPARMOR_PROFILE` to the loaded profile name.
