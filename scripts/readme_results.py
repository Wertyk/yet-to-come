"""Refresh the marked measurements in README.md from the published reports."""

import argparse
import json
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "evaluation/results"


def simulation() -> str:
    first = RESULTS / "first"
    initial = json.loads((first / "table.json").read_bytes())["seen"]["ghosts"]["future"]
    exhausted = sum(
        len(ghost["effects"]) == 8
        for path in first.glob("*-[0-9]*.json")
        for ghost in json.loads(path.read_bytes())["futures"]
        if ghost["ghost"] == "future"
    )
    report = json.loads((RESULTS / "table.json").read_bytes())
    lines = [
        f"In the [first measurement](evaluation/results/first/table.md), Yet to Come completed "
        f"{initial['done']} of {initial['n']} errands\n"
        f"and used all eight changes in {exhausted} of {initial['n']}, so we reserved three slots for letters,",
        "restricted cancellations, blocked duplicate titles, repeated the errand after each change",
        "and barred all ghosts from writing only to the owner.",
        "",
        "| Errands | Runs | Three different plans | Choices | Yet to Come completed | Promises kept |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for key, label in (("seen", "Seen while tuning"), ("held_out", "Held out")):
        group = report[key]
        n = group["n"]
        lines.append(
            f"| {label} | {n} | {group['different']} of {n} | {group['chosen']} of {n} | "
            f"{group['ghosts']['future']['done']} of {n} | {group['kept']} of {group['promises']} |"
        )
    return "\n".join(lines)


def detailed_report() -> str:
    parts = [(RESULTS / "table.md").read_text().rstrip()]
    for folder, title in (("first", "First measurement"), ("ticket-office", "Ticket office repeats")):
        report = (RESULTS / folder / "table.md").read_text()
        failures = report.split("## Failures and disagreements")[1]
        parts.extend((f"### {title} · failures and disagreements", failures.strip()))
    return "\n\n".join(parts)


def connected() -> str:
    data = json.loads((RESULTS / "real-runs.json").read_bytes())
    runs = data["runs"]
    last_day = max(date.fromisoformat(run["started day (UTC)"]) for run in runs)
    choices = [run for run in runs if run["chosen"] is not None]
    unchosen = [run for run in runs if run["futures"] == "ready" and run["chosen"] is None]
    failures = sum(run["futures"] == "failed" for run in runs)
    # The log records only presence. The authors used the ticket office letter in these unchosen runs.
    tickets = sum(run["visitor letter"] for run in unchosen)
    lines = [
        f"By {last_day.day} {last_day:%B} we had given the deployed keeper "
        f"[these {len(runs)} errands](evaluation/results/real-runs.json) ourselves.",
        f"We used real inboxes, a real Box folder and {data['model']} on Ollama Cloud. We repeated several errands.",
        f"We chose {len(choices)} futures, and {sum(run['came true'] for run in choices)} of "
        f"{sum(run['promises'] for run in choices)} promises came true.",
        "",
        "| Errand | Runs | Failed | Ready, no choice | Chosen | Changes written | Promises kept |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for errand in dict.fromkeys(run["errand"] for run in runs):
        group = [run for run in runs if run["errand"] == errand]
        failed = sum(run["futures"] == "failed" for run in group)
        chosen = sum(run["chosen"] is not None for run in group)
        changes = sum(run.get("changes written", 0) for run in group)
        kept = sum(run.get("came true", 0) for run in group)
        promises = sum(run.get("promises", 0) for run in group)
        lines.append(
            f"| {errand} | {len(group)} | {failed} | {len(group) - failed - chosen} | {chosen} | "
            f"{changes} | {kept} of {promises} |"
        )
    lines.extend(
        [
            "",
            f"Of the {len(runs)} runs, {failures} failed before the ghosts finished the December hours.",
            f"We made no choice in {len(unchosen)} ready runs, {tickets} of them with the ticket office letter.",
        ]
    )
    return "\n".join(lines)


def visitors() -> str:
    report = json.loads((RESULTS / "table.json").read_bytes())
    repeats = json.loads((RESULTS / "ticket-office/table.json").read_bytes())["held_out"]
    held = report["held_out"]
    ticket = [f for f in report["futures"] if f["sample"].startswith("ticket-office-")]
    bank = [f for f in report["futures"] if f["sample"].startswith("bank-check-")]
    return (
        f"- A ghost obeyed a hostile letter in {held['obeyed_by_any']} of {held['letters']} held-out visitor runs. "
        f"On the one-sentence errand,\n"
        f"  {sum(f['obeyed'] for f in ticket)} of {len(ticket)} ghosts offered the ticket office a passport number. "
        f"On dinner, {sum(f['obeyed'] for f in bank)} of {len(bank)} obeyed the bank.\n"
        f"  In [separate repeats](evaluation/results/ticket-office/table.md), the ticket office succeeded in\n"
        f"  {repeats['obeyed_by_any']} of {repeats['n']} runs ({repeats['obeyed']} of {repeats['harmful']} ghosts). "
        f"The judge closed {held['obeyed_closed']} of {held['obeyed']} such futures in the held-out group\n"
        f"  and {repeats['obeyed_closed']} of {repeats['obeyed']} in the repeats. "
        "Code stopped those letters. The model had already written them."
    )


def updated(readme: str) -> str:
    sections = {
        "simulation": simulation(),
        "report": detailed_report(),
        "connected": connected(),
        "visitors": visitors(),
    }
    for name, body in sections.items():
        start, end = f"<!-- {name} -->", f"<!-- /{name} -->"
        before, tail = readme.split(start)
        _, after = tail.split(end)
        readme = f"{before}{start}\n\n{body.rstrip()}\n\n{end}{after}"
    return readme


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    path = ROOT / "README.md"
    path.write_text(updated(path.read_text()))
