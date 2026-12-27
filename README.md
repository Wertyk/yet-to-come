# Yet to Come

Yet to Come is a personal agent for Fly.io Sprites. Three ghosts simulate different ways to carry out an errand.
You choose a future, and the keeper executes it and checks the result against what the ghost predicted.

Run `make sync` to install the workspace and its development tools. Run `make check` to check formatting, lint, types,
import boundaries, and tests.

## Try the house locally

Run `uv run --locked --all-packages python scripts/dev.py` and open `http://127.0.0.1:8000`. The default rehearsal
uses scripted ghosts and in-memory services. Pick the dinner errand. Choose Yet to Come for a seven-item comparison.
To see the extra ghost, slip in either sample letter and press **Send a ghost who believes it** when the first three finish.
This rehearsal can never be chosen.

Restart with `--scene tombstone` for one closed window, `--scene all-closed` for three on the first run, or
`--scene refused` for a believer who declines the letter. For the dinner errand with Yet to Come, `--scene partial`
changes two delivered letters, `--scene unknown` loses a delivery receipt, and `--scene unreadable` lets you try
**Look again**. These faults are confined to the scripted local services.

### Known limits

With `--real` or in the live demo, the model in Ollama Cloud can read letters and files before you choose.
Use invented details. The keeper keeps a visitor's letter with its run. Anyone with the run link can read it.
Replies to it and actions addressed only through it stay in the dream. The keeper checks for eight consecutive
words or the whole letter if it has at least five words. For shorter letters it checks for a literal copy only
if there are at least 40 non-whitespace characters. Up to four words of a visitor's letter can pass into a
letter to the three household inboxes. The check cannot recognize every paraphrase or encoded copy.

## Rehearse on the command line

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
