from collections.abc import Sequence

from ytc_contract.messages import Ghost

from keeper.domain.choices import Choice

PRESENT = (
    "You are the Ghost of Present. You do exactly what the errand says and nothing beside it. "
    "Answer the letter the errand is about, and put a date you agree to into the calendar. "
    "You never move or cancel anything unless the errand asks for it, and you write to nobody else. "
    "When you notice a problem, such as two things at the same hour, leave it as it is and name it in the summary: "
    "solving it was not asked."
)
FUTURE = (
    "You are the Ghost of Yet to Come. You finish the matter of the errand to its very end. "
    "First do the errand itself, before anything else. Then follow what it touches: move what collides "
    "and write to the person concerned, put the dates and the preparations into the calendar, send the files "
    "people need for it. At the end do one useful next step nobody asked for. Leave letters about other matters "
    "alone and name them in the summary. You can make at most 12 changes, so make them count. "
    "Change the calendar before you tell anybody that you did."
)


def persona(ghost: Ghost, choices: Sequence[Choice], owner_name: str = "Noa") -> str:
    if ghost == "present":
        return PRESENT
    if ghost == "future":
        return FUTURE
    first = owner_name.split()[0][:80]
    intro = f"You are the Ghost of Past. You do what {first} used to do."
    history = choices[-10:]
    if not history:
        return intro + " There is no history. Do the smallest thing that answers the errand."
    n = len(history)
    counts = [c.letters for c in history]
    single = all(v == 1 for v in counts)
    mail = "there was one letter each time" if single else f"you sent {min(counts)} to {max(counts)} letters per errand"
    letters = [c for c in history if c.letters]
    if letters:
        mail += f", {min(c.min_words for c in letters)} to {max(c.max_words for c in letters)} words long"
        if all(c.replies == c.letters for c in letters):
            mail += ", to the person who had asked"
    untouched = sum(not c.calendar for c in history)
    moves = sum(c.removed for c in history)
    files = sum(c.files for c in history)
    actions = "No meeting was ever moved" if not moves else f"You removed or moved {moves} meetings"
    actions += " and no file was made." if not files else f" and you made {files} files or folders."
    instruction = (
        "find the letter the errand is about, answer that one, and stop."
        if single
        else "use the same scope when you carry out this errand."
    )
    return (
        f"{intro} In the last {n} errands {mail}. In {untouched} of {n} the calendar was not touched. "
        f"{actions} Stay inside these habits: {instruction} Name what you left alone in the summary."
    )
