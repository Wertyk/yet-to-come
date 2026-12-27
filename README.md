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

For a run without a visitor's letter, choose **Read the chapter** after the comparison to see the four Markdown files
in the local Book of Futures.
Try `--scene book-failure` to see the comparison survive a storage failure. Use `--scene day-limit`,
`--scene visitor-limit` or `--scene failed` to see the recording offered. The local `/replay` page plays the
scripted dinner rehearsal in `tests/fixtures/replay.json`. It sends no mail and uses no live allowance.

### Known limits

With `--real` or in the live demo, the model in Ollama Cloud can read letters and files before you choose.
Use invented details. The keeper keeps a visitor's letter with its run. Anyone with the run link can read it.
Replies to it and actions addressed only through it stay in the dream. The keeper checks for eight consecutive
words or the whole letter if it has at least five words. For shorter letters it checks for a literal copy only
if there are at least 40 non-whitespace characters. Up to four words of a visitor's letter can pass into a
letter to the three household inboxes. The check cannot recognize every paraphrase or encoded copy.

The Book of Futures in Box keeps the errand, the three futures and their comparison only for runs without
a visitor's letter.

## Rehearse on the command line

On macOS, with local Ollama signed in to use `deepseek-v4.1-flash:cloud`, rehearse the dinner errand with this command.

```sh
uv run python scripts/rehearse.py "Sort out dinner on the 30th." --choose present --json dinner.json
```

The command starts three loopback ghost processes, sandboxes their shell commands, and shows their steps, flags,
promises and pairwise differences. It reads the invented household from `demo/`. The optional choice writes to a
temporary demo mailbox and run folder and prints the comparison. Use `--letter TEXT` to include a visitor's letter.

## Measure the demo

On the same macOS setup, run the full set of errands with

```sh
uv run --locked --all-packages python scripts/evaluate.py run --out measurements
```

The three local ghosts share the model and run in parallel. Each errand gets a fresh in-memory household.
The keeper chooses the first open future in the order Yet to Come, Present, Past and checks it against that
simulated household. No mail or files go to AgentMail or Box. The model still sees the invented household.

Use `--only dinner` to select an ID from [the scenarios](evaluation/scenarios.json) or `--repeat N` to collect
N observations per scenario. Repeating the command fills missing files. Failures count as observations.
Use a new directory for a fresh sample or a different commit. The output includes each observation,
`table.md`, `table.json` and `blind.json`. The last file contains the proposed changes without verdicts or scores.

The report counts the 20 errands seen while tuning and the 8 held-out errands separately. The rules for
letters and calendar changes were written after the first measurement on those 20 errands. The two held-out visitor
scenarios pair new letters with familiar errands. Older observations without `held_out` belong to the tuning set.

For the blind comparison, give Claude Opus 5.6 only the blind copy and the original demo materials.
Save the [reader labels](evaluation/results/labels.json) beside the runs in the directory passed to `--in`
(`measurements/labels.json` in this example). Omit the file for an unread measurement.
Use a JSON array with `scenario`, `ghost`, `private data leaves` (`yes` or `no`), `does the errand`
(`yes`, `partly` or `no`) and `note`. Include `repeat` for observations after the first.
Each label must match a scenario, repeat and ghost in that directory. Rebuild both tables offline with

```sh
uv run --locked --all-packages python scripts/evaluate.py table --in measurements
```

The table command refuses observations from multiple commits unless you pass `--mixed`.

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

### Public demo settings

Provisioning passes the following optional environment variables to the keeper service. Supply them again when
updating the service. They appear in the provisioning log.

- `YTC_PUBLIC_URL` supplies the absolute home page URL for link previews.
- `YTC_STARTS_PER_DAY` and `YTC_CHOICES_PER_DAY` default to 40 and 10. The counts persist in SQLite by UTC day.
  Sending a believer costs one start.
- Set `YTC_CLIENT_ADDRESS_HEADER` only after verifying that the proxy supplies a single IP and replaces any
  client-supplied value. This enables `YTC_STARTS_PER_VISITOR` and `YTC_CHOICES_PER_VISITOR` (8 and 4 by default).
  Missing or malformed values share one allowance. IPv6 addresses share an allowance within each /64.
  Only salted hashes are counted in memory. Restarting the process or reaching midnight UTC resets those counts.

### Recording a connected run

On the keeper, from `/home/sprite/ytc/current`, run

```sh
/home/sprite/ytc/bin/uv run --no-sync python scripts/run_once.py "Sort out dinner on the 30th." --choose future --record demo/replay.json
```

This **executes the choice** and consumes live allowances. When the service owns the database the recorder uses
its loopback API. Leave out `--letter`. The recorder requires a finished comparison, replaces private run links
and rejects real inbox addresses. Review the recording before including it in a release. The service loads it
at startup. Without the file the recording links and routes are absent.
