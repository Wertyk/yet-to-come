from ghost.domain.loop import Batch, Call, Life
from ytc_contract.messages import MODEL_TURNS


def test_a_turn_keeps_its_original_transcript_and_budget() -> None:
    life = Life.start("Remember past choices.", "Check the mail.", MODEL_TURNS)
    call = Call("one", "list_messages", "{}")
    turn = life.answer("Checking.", (call,))
    assert isinstance(turn, Batch)
    resumed = turn.resume(("One invitation.",))
    assert isinstance(resumed, Life)
    assert resumed.remaining == 19
    assert [m.role for m in resumed.messages] == ["system", "user", "assistant", "tool"]
    assert life.remaining == 20
    assert [m.role for m in life.messages] == ["system", "user"]
    assert resumed.messages[2].calls == (call,)
    assert resumed.messages[3].tool_call_id == call.id


def test_turn_reminders_list_only_accepted_changes() -> None:
    from dataclasses import replace

    life = Life.start("Past", "Dinner", MODEL_TURNS)
    no_letter = replace(life, remaining=4, changes=("Saved a file.",))
    assert no_letter.question()[-1].content == (
        "4 turns are left and you have written to nobody. If the errand asks to tell or answer somebody, "
        "send it now with what you know and say in it what you are not sure of.\n"
        "Changes you made:\n1. Saved a file."
    )
    sent = replace(life, remaining=4, changes=("Sent a letter.",), has_letter=True)
    assert sent.question()[-1].content == (
        "4 turns are left. If the errand itself is not done yet, do it now.\nChanges you made:\n1. Sent a letter."
    )
    final = replace(sent, remaining=1, changes=("Sent a letter.", "Saved a file."))
    assert final.question()[-1].content == (
        "This is your last turn. Call finish with your summary. Tell the owner only about the changes in this list; "
        "whatever else you planned was not done, say so.\nChanges you made:\n1. Sent a letter.\n2. Saved a file."
    )
