from typing import Annotated

from pydantic import AfterValidator, Field, ValidationError

from ytc_contract.messages import CALLS_PER_TURN, ToolInvocation, WireModel


class Run(WireModel):
    command: Annotated[str, Field(min_length=1)]


class Finish(WireModel):
    summary: Annotated[str, AfterValidator(str.strip), Field(min_length=1, pattern=r"\S")]


def selected_calls(calls: list[ToolInvocation], *, last_turn: bool) -> tuple[list[ToolInvocation], int]:
    selected = []
    for call in calls[:CALLS_PER_TURN]:
        if not last_turn or call.name == "finish":
            selected.append(call)
        if call.name == "finish":
            try:
                Finish.model_validate(call.arguments)
            except ValidationError:
                continue
            break
    return selected, max(0, len(calls) - CALLS_PER_TURN)
