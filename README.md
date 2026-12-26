# Yet to Come

Yet to Come is a personal agent for Fly.io Sprites. Three ghosts simulate different ways to carry out an errand.
You choose a future, and the keeper executes it and checks the result against what the ghost predicted.

Run `make sync` to install the workspace and its development tools. Run `make check` to check formatting, lint, types,
import boundaries, and tests.

On macOS, with local Ollama signed in to use `deepseek-v4.1-flash:cloud`, rehearse the dinner errand with this command.

```sh
uv run python scripts/rehearse.py "Sort out dinner on the 30th." --choose present --json dinner.json
```

The command starts three loopback ghost processes, sandboxes their shell commands, and shows their steps, flags,
promises and pairwise differences. It reads the invented household from `demo/`. The optional choice writes to a
temporary demo mailbox and run folder and prints the comparison. Use `--letter TEXT` to include a visitor's letter.

## Provisioning the Sprites

Run `scripts/provision.sh` for initial setup or a repair. It registers the keeper as `http` on port 8080, sets
the keeper's `url_auth` to `sprite`, and prints the setting. This makes a previously published demo private.
The ghost template and its three forks use the `ghost` service. Provisioning restores private access to both
the Sprite URL and the named service on each ghost.

After provisioning, run `scripts/provision.sh --public`. It closes any public ghost URLs before prompting.
Type `public` to publish the keeper. Share its short
address, `https://<sprite>-<suffix>.sprites.app/`. Fly also opens the organization-qualified address for the same
`http` service. [Fly Sprites quickstart](https://docs.fly.io/sprites/quickstart)

For code updates during judging, run `scripts/provision.sh --keep-public`. It performs ordinary provisioning
and prints the keeper's existing `url_auth`. A public keeper stays public and a private keeper stays private.
