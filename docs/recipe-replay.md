# Replay a stored recipe in the staging worker

Run the candidate image twice, once against a disposable checkout for each repository. Use the same image ID for both runs. The staging broker must be from the matching revision and configured for the staging work and cache directories. Each checkout lives under `$work/.sadoc-checkouts/OWNER__REPO` and is writable by the orchestrator and readable by the broker's Podman account. Use the source revision corresponding to each saved recipe.

The replay command takes three arguments.

```text
/opt/sadoc/replay-recipes SNAPSHOT OWNER/REPO ABSOLUTE_CHECKOUT
```

Mount a standalone SQLite snapshot with a `repo_setup` table containing `repo`, `status`, `setup_command` and `verify_command`. Include `ci_only` to print the checks reserved for CI. A snapshot with only these columns and the two selected rows is sufficient. Finish writing the snapshot before mounting it read-only. Keep it outside the checkout and cache.

Run the following as the staging orchestration user. Set `image` to the candidate image ID, `snapshot` and `seccomp` to the absolute paths of the snapshot and generated worker seccomp profile, `work` and `cache` to the staging broker's absolute paths, and `recipe_socket` to its Unix socket. Set `browser_repo` and `database_repo` to the two owner-qualified names. On hosts enforcing AppArmor, set `SADOC_APPARMOR_PROFILE` to the same worker profile used by the deployment.

```bash
set -euo pipefail
security=(--cap-drop ALL --security-opt no-new-privileges
          --security-opt "seccomp=$seccomp" --security-opt systempaths=unconfined)
if [[ -n ${SADOC_APPARMOR_PROFILE:-} ]]; then
    security+=(--security-opt "apparmor=$SADOC_APPARMOR_PROFILE")
fi

for repo in "$browser_repo" "$database_repo"; do
    checkout="$work/.sadoc-checkouts/${repo/\//__}"
    podman run --rm --pull=never --userns=keep-id:uid=1000,gid=1000 --user=1000:1000 \
        "${security[@]}" --env SADOC_HOST_RECIPES=1 --env "SADOC_CACHE_DIR=$cache" \
        --mount "type=bind,src=$checkout,dst=$checkout" \
        --mount "type=bind,src=$cache,dst=$cache" \
        --mount "type=bind,src=$snapshot,dst=/input/recipes.db,readonly" \
        --mount "type=bind,src=$recipe_socket,dst=/run/sadoc-host/recipes.sock,readonly" \
        --entrypoint /opt/sadoc/replay-recipes \
        "$image" /input/recipes.db "$repo" "$checkout"
done
```

The runner opens the database read-only, closes it, starts the image's Pi RPC process and checks the shell's isolation. It runs the saved setup and verification together so environment changes carry over. The command prints the shell exit code and its output tail. A failed setup, failed check, cancellation or RPC error produces a nonzero process exit. CI-only notes describe excluded checks. Package installation can use the network. The replay needs only the staging recipe socket, checkout, cache and snapshot.

For a recipe that uses a private release asset, mount the operator TOML outside the checkout and cache, and add `--config /input/config.toml` to the replay arguments. Supply the orchestrator's usual GitHub identity. An installation configured in App mode also needs its signer socket. The runner downloads only the assets declared for the selected owner/repository, checks each SHA-256, and mounts them read-only at `$SADOC_RELEASE_INPUTS` inside the recipe shell. SETUP can use the project's own manifest, extraction and required-file checks with the staged archive. Use the same owner and per-repository settings as the worker.

For automatic help bundle discovery, the checkout's `help/publication.json`
only triggers a lookup. Sadoc verifies the repository identity and reads a
single default-branch tree from GitHub, including the `help:release-inputs`
marker in `package.json`. The catalog's `guides` object maps identifiers to
publications. Each `src/lib/help/*-publication.json` file holds one more
publication. Sadoc skips drafts and reads `bundle.releaseTag`,
`bundle.assetName` and `bundle.sha256` for each published guide. All assets
must belong to the same repository. No project command runs during resolution.

Sadoc rejects truncated trees, symlink manifests, files over 1 MiB, more than
64 standalone publications, more than 128 assets and duplicate asset names.
A failed lookup or verification stops the operation. Nested discovery and
verification share the same pins and staged files. The next job resolves the
pins again before consulting the build cache. To replay a historical set of
pins, use a fixed `release_inputs` list with automatic discovery disabled.
