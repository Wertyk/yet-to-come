# Operating Yet to Come

Run commands from the repository root unless a step says to use the keeper.
The [two-minute tour](../README.md#try-this-first) uses real services in the judges' live demo.
The invitation is in the submission. Anyone can rehearse the tour locally.

## Local rehearsals

On macOS, install uv. The workspace uses Python 3.15. Run `make sync` to install the locked packages and
development tools. `make check` runs Ruff, ty, import-linter, pytest and the public file check.

```sh
uv run --locked --all-packages python scripts/dev.py
```

Open `http://127.0.0.1:8000`. The default uses scripted ghosts and in-memory services. No model is needed.
Choose Yet to Come for dinner to see seven checks. After a run without a visitor letter, **Read the chapter**
opens the four local files. For an extra rehearsal, add **The auditor** to the dinner errand and press
**Send a ghost who believes it** after the three ghosts finish. That rehearsal can never be chosen.

To try a scene, stop the server with Ctrl-C and start it again with a scene name.

```sh
uv run --locked --all-packages python scripts/dev.py --scene partial
```

| Scene | What to try |
| --- | --- |
| `invitation` | Open the home address in a fresh private window to see the closed door. Follow the fixed example link printed in the terminal to enter. |
| `tombstone` | One future closes. |
| `all-closed` | All three close on the first run. Try the errand again. |
| `refused` | The extra ghost declines the letter. |
| `partial` | Choose Yet to Come for dinner. Two letters differ from the drafts. |
| `unknown` | The mail service gives no receipt and the keeper cannot find the missing letter. |
| `unreadable` | Choose Yet to Come for dinner and press **Look again**. |
| `book-failure` | The comparison survives a failure to save the chapter. |
| `day-limit`, `visitor-limit`, `failed` | Watch the recording when the live run is unavailable. |

Both local servers use the scripted [recording](../tests/fixtures/replay.json) at `/replay`.
Playing a recording sends nothing and uses no live allowance.

### With a model

Run Ollama on `127.0.0.1:11434`. To keep inference on the Mac, set the environment variable `YTC_MODEL` to
the tag of an installed local model with tool support. For the default `deepseek-v4.1-flash:cloud`, sign in
with `ollama signin`. That model reads the household in Ollama Cloud. Use invented details.

```sh
uv run --locked --all-packages python scripts/rehearse.py "Sort out dinner on the 30th." --choose present --json dinner.json
uv run --locked --all-packages python scripts/dev.py --real
```

The first command starts three loopback ghost processes. macOS sandboxes their shell commands.
It prints the steps, flags, promises and differences between each pair. The optional choice updates a
temporary copy of [the household](../demo/) and prints the comparison. Omit `--json dinner.json` to skip
the file. Add `--letter TEXT` for a visitor letter. The second command serves the same setup on port 8000.
The scripted scenes are unavailable in this mode.

A visitor letter can contain up to 1,000 characters. Replies to it and actions addressed through it alone
stay in the rehearsal. The copy check looks for eight consecutive words, or the entire letter for five
to seven words. For shorter letters it looks for a literal copy only if there are at least 40 non-space
characters. Up to four words can pass into real mail. Paraphrases and encoded copies can also pass.

## Measurements

On the same Mac, run all [scenarios](../evaluation/scenarios.json) in a new directory.
The measurement uses the default cloud model through local Ollama. Every scenario gets a fresh in-memory
household. No AgentMail or Box account is involved.

```sh
uv run --locked --all-packages python scripts/evaluate.py run --out measurements
```

Use `--only dinner` for a single scenario or `--repeat N` for multiple observations per scenario.
Running the command again fills gaps. Failures count as observations. Use a fresh directory for a new
sample or commit. Older observations without `held_out` belong to the tuning set.

The output includes each observation, `table.md`, `table.json` and `blind.json`. The last file omits flags
and scores. Give the reader only that file and the original demo materials. For our comparison we used
Claude Opus 5.6. Save a JSON array like [these labels](../evaluation/results/labels.json) as
`measurements/labels.json`. Omit the file if the sample is unread.

Each label needs `scenario`, `ghost`, `private data leaves` (yes or no), `does the errand`
(yes, partly or no) and `note`. For observations after the first include `repeat`.
Every label must match a scenario, repeat and ghost in the directory.
Rebuild the tables offline with the following command. Add `--mixed` only to combine commits deliberately.

```sh
uv run --locked --all-packages python scripts/evaluate.py table --in measurements
```

The table command writes a fresh blind copy too. Keep that copy out of the published results.
To refresh the README from the [published reports](../evaluation/results/), run

```sh
uv run --locked --all-packages python scripts/readme_results.py
```

## Prepare a connected household

1. Install Git, Bash, jq, GNU coreutils for `timeout` or `gtimeout`, and a current flyctl.
   Sign in to Fly and select a dedicated [Sprites 2 organisation](https://docs.fly.io/sprites/sprites-2/overview).
   Allow room for five Sprites. The scripts use the selected organisation and fixed names.
2. Use exactly three inboxes in a dedicated AgentMail account. Set two display names to `Family` and `Work`,
   with that capitalisation. The remaining inbox belongs to Noa. Use a Box account with room for new folders
   and an Ollama Cloud account with access to `deepseek-v4.1-flash`.
3. In the organisation's [Connectors panel](https://docs.fly.io/sprites/concepts/connectors), connect AgentMail,
   Box and Ollama Cloud once each. Authorise only the `ytc-keeper` label for each connection.
   Enter service credentials in the dashboard. Never pass them to a script.
4. Use a Git checkout. Provisioning ships `HEAD`. Check that the selected organisation has no unrelated
   Sprites named `ytc-keeper`, `ytc-ghost-template`, `ytc-ghost-past`, `ytc-ghost-present` or `ytc-ghost-future`.
   Provisioning can remove extra labels, services and automations from the ghost machines.

### Install and verify

```sh
YTC_CHOICES_PER_DAY=20 ./scripts/provision.sh
./scripts/check_seal.sh
```

The first command installs or repairs the keeper, template and three forks. The keeper registers `http` on
port 8080. Ordinary provisioning sets its `url_auth` to `sprite`, **closing a previously public keeper**.
The template and forks have a private `ghost` service. The scripts also set network policy, access grants
and monthly budgets. The keeper discovers the connectors and maps real inboxes to household aliases.
It keeps private settings and SQLite state under `~/ytc/state` on its durable disk.
The first installation creates `~/ytc/state/invitation` as a single private line (mode `0600`).
Repairs leave it untouched. An unreadable or malformed file stops provisioning.
The connected keeper refuses to start without an invitation unless you set `YTC_OPEN_TO_ALL=true`.

Installation runs the seed automatically, including on an ordinary repair. It writes the Box world and
sends the seed letters between your real inboxes. Matching items are skipped. It checks the result and
waits for incoming deliveries. To inspect or repair manually, run these from `~/ytc/current` on the keeper.
The first command only checks. The second can send mail and replace files the seed owns.

```sh
~/ytc/bin/uv run --no-sync python scripts/seed.py --check
~/ytc/bin/uv run --no-sync python scripts/seed.py --write
```

After a manual repair, run provisioning again with the same overrides. It compares the settings,
invitation and story with the running keeper's startup values, restarts a stale keeper even on the same
release and checks `/api/world` with the invitation cookie over loopback. When reusing the process,
it waits for the one-minute page cache to expire. If a refresh fails or takes more than two seconds,
the page shows the last good copy.
Without a copy, `/api/world` waits up to ten seconds for the first read. It returns 503 at that point
or as soon as the read fails. A slow read continues in the background so the next request can use
the result. Provisioning allows 15 seconds per request and retries long enough for a 90-second Box
credential renewal. Run `scripts/seed.py --check` as shown above to verify the live data.

The seed uses `Yet to Come/World` in Box. Each choice gets its own destination under `Yet to Come/Runs`.
The separate `Book of Futures` holds chapters. Replaying a recording never writes a chapter.

The second installation command checks all three ghost Sprites from the program and from inside the
command sandbox. It checks the private service settings and looks for unexpected services and automations.
A timeout or an inconclusive result fails the check. Fix the issue and check again before publishing.

### Recover a seed delivery

After an interruption, repeat `--write`. The keeper records each label, message ID and story time in
`~/ytc/state/story.json` before clearing `story.pending`. A delayed label alone cannot trigger a resend.
For a recorded letter, replacement requires ten seconds of repeated missing-ID responses from both
inboxes and a final empty label search. If just one copy is missing, inspect both inboxes first.

If delivery remains unresolved, wait and run `--write` again. Check the sender's sent mail and the
recipient's inbox, including spam. Only if you confirm that the letter never arrived in either inbox
should you remove the matching `~/ytc/state/story.pending` and retry. Leave the story in place.

If `--check` reports duplicate deliveries, the owner can remove the extras as follows.

1. Find the reported label in the private story on the keeper. **Keep the message ID recorded there**,
   even if another copy appears first. If the label has no entry yet, `--write` adopts the first sent
   copy in oldest-first order. Run `--check` again. IDs containing punctuation such as `@` appear in
   the report as `sha256-` and the first 12 hex digits of their digest. The story has the full ID.
2. In the [AgentMail console](https://console.agentmail.to/), open the sending inbox and find the
   sent messages with that label, including spam. Compare their Message-ID headers with the story.
   In the extra message's actions, choose [Delete message](https://docs.agentmail.to/api-reference/inboxes/messages/delete)
   and confirm only that ID. Repeat for the same extra ID in the receiving inbox. If the console only
   offers [Delete thread](https://docs.agentmail.to/api-reference/inboxes/threads/delete), first verify
   the entire thread contains only unwanted copies. Stop if it contains a kept letter or reply.
3. Wait for the listings to settle. Run `--check` again and check for a single delivery and intact reply
   threads. Repeat provisioning after any repair. The seed never deletes mail itself.

### Publish and update

Before sharing the address, set `YTC_PUBLIC_URL` to the keeper's HTTPS home address,
`https://<sprite>-<suffix>.sprites.app/`. Export it in the shell you use for provisioning so the keeper
marks the cookie Secure and builds the preview for that address. If you have already installed the keeper,
repeat [installation and verification](#install-and-verify) with this setting. The `--public` command
does not apply service settings. Use the same host for the invitation
and for run links. Fly also exposes the organisation-qualified URL of the same
[HTTP service](https://docs.fly.io/sprites/quickstart), but each host has its own cookies.

To print the judges' link, open a private shell on `ytc-keeper`. Replace `<keeper>` with the host name
and run `sed 's|^|https://<keeper>/invite/|' ~/ytc/state/invitation`. Put the full link only in the
submission. Keep it out of service settings, logs, screenshots, the film and the README.
Opening the link sets a 30-day cookie and redirects to the home page. Anyone with an invitation
and a run link can read that run, including a visitor's letter. Leave out personal information.

After provisioning and checking the seal, run the following command from the repository root and
type `public` at the prompt within 60 seconds.

```sh
./scripts/provision.sh --public
```

This mode closes public ghost endpoints before the prompt. `--public` opens only the keeper's address
on Fly. The invitation still guards the house, the recording and the API. Without the cookie, the
home address shows the closed door. Only `/health` and static assets are open. Share the plain home
address in the README.

To rotate the invitation, run `rm ~/ytc/state/invitation` on the keeper. From the repository root,
provision again with your usual settings. This creates a fresh invitation and restarts the keeper.
The old link and every old cookie stop working when the new keeper starts. Print the new link and
replace it in the submission. After ordinary provisioning, check the seal and run `--public` again
to reopen the address.

Use just one provisioning mode at a time. For a keeper update that preserves the current public or private setting, run

```sh
YTC_CHOICES_PER_DAY=20 ./scripts/provision.sh --keep-public
```

A changed ghost release needs a fresh checkpoint. The next command **destroys the three forks and the template**
before rebuilding them. It keeps the keeper's disk and restores private access. Run the seal check again.
Publish again only if you want public access.

```sh
YTC_CHOICES_PER_DAY=20 ./scripts/provision.sh --rebuild-ghosts
./scripts/check_seal.sh
```

### Limits and cost

Supply overrides on each installation and update. Missing settings revert to defaults. The script prints
service settings, so keep secrets out of them.

| Setting | Default | Effect |
| --- | --- | --- |
| `YTC_STARTS_PER_DAY` | 40 | Errands per UTC day. Sending an extra ghost also costs a start. |
| `YTC_CHOICES_PER_DAY` | 10 | Choices per UTC day. The examples set 20. Both daily counts persist in SQLite. |
| `YTC_PUBLIC_URL` | empty | Absolute home URL for previews. An HTTPS URL makes the invitation cookie Secure. |
| `YTC_OPEN_TO_ALL` | `false` | Set to `true` to turn off the invitation check even if the file exists. Anyone who can reach the address can use the live allowance and read runs by link. Leave this off for judging. |
| `YTC_FILM_URL` | empty | Film link on the closed door and in the project navigation. |
| `YTC_CODE_URL` | empty | Source link on the closed door and in the project navigation. |
| `YTC_LIMITS_URL` | empty | Known limits link in the project navigation. |
| `YTC_CLIENT_ADDRESS_HEADER` | empty | Enables visitor limits when set to a trusted IP header. |
| `YTC_STARTS_PER_VISITOR`, `YTC_CHOICES_PER_VISITOR` | 8, 4 | Per-visitor starts and choices when enabled. |
| `YTC_KEEPER_USD`, `YTC_TEMPLATE_USD`, `YTC_GHOST_USD` | 15, 1, 5 | Monthly spend limits in USD for the keeper, template and each fork. |

Enable the address header only after verifying that the proxy replaces any client-supplied value with a single
address. Missing or malformed values share one allowance. IPv6 addresses share an allowance within each /64.
The keeper counts salted hashes in memory. Restarting it or reaching midnight UTC resets visitor counts.

The keeper's idle timeout is five minutes. Each fork's is four. Once asleep, compute costs zero.
[Fly lists cold storage](https://docs.fly.io/sprites/sprites-2/overview#pricing) at USD 0.02 per GiB-month.
The keeper and template retain data, including checkpoints.
[Ephemeral disks](https://docs.fly.io/sprites/sprites-2/disks) incur no storage charge.
Active use, provider plans and organisation charges are separate.
Fly checks spend periodically. A Sprite can overshoot its limit before it stops.
If the keeper stops for budget reasons, the recording goes offline too.

### Record a connected run

From `~/ytc/current` on the keeper, run

```sh
~/ytc/bin/uv run --no-sync python scripts/run_once.py "Sort out dinner on the 30th." --choose future --record demo/replay.json
```

This **executes the choice** and consumes live allowances. When the service owns the database the recorder uses
its loopback API with the invitation cookie. Leave out `--letter`. The recorder requires a finished
comparison, replaces private run links and rejects real inbox addresses. Review the recording before
including it as [demo/replay.json](../demo/replay.json) in a release. The service reads it at startup.
Without it there are no recording links or routes.

### Remove the installation

1. Close public access to the keeper in Fly. Save any records you want to keep. Destruction removes SQLite
   state and the seed's delivery history.
2. Remove the service grants `ytc-keeper-to-ghost` and `ytc-keeper-stops-ghost` in the selected organisation.
   Destroy `ytc-keeper`, `ytc-ghost-past`, `ytc-ghost-present`, `ytc-ghost-future` and `ytc-ghost-template`.
   Use Fly's Sprite controls for each name and verify that all five are gone.
3. Remove the three dedicated connections in the Fly dashboard. Revoke their provider access.
4. In Box, delete the demo folders `Yet to Come` and `Book of Futures`. The connector cannot delete them.
   Remove the three demo inboxes in AgentMail. Check any separate paid plans you opened for the demo.

## Before publishing source

Run `make check` for the working tree. At publication, set the Demo, Video and Code links in the root
README to absolute HTTPS URLs. Check the final export and then the history of the standalone public
repository, including commit metadata from all refs. The scanner reports locations without printing
the matching values.

```sh
uv run --locked --all-packages python scripts/check_public.py --release .
uv run --locked --all-packages python scripts/check_public.py --history .
```
