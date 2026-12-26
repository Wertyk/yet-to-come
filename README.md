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
