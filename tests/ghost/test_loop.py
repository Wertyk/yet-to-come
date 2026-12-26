from ghost.domain.loop import Batch, Call, Life


def test_a_turn_keeps_its_original_transcript_and_budget() -> None:
    life = Life.start("Remember past choices.", "Check the mail.")
    call = Call("one", "list_messages", "{}")
    turn = life.answer("Checking.", (call,))
    assert isinstance(turn, Batch)
    resumed = turn.resume(("One invitation.",))
    assert isinstance(resumed, Life)
    assert resumed.remaining == 13
    assert [m.role for m in resumed.messages] == ["system", "user", "assistant", "tool"]
    assert life.remaining == 14
    assert [m.role for m in life.messages] == ["system", "user"]
    assert resumed.messages[2].calls == (call,)
    assert resumed.messages[3].tool_call_id == call.id
