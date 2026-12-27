import asyncio
from collections.abc import Awaitable, Callable, Mapping
from hashlib import sha256

from pydantic import TypeAdapter, ValidationError
from ytc_contract.calls import Run as RunCommand
from ytc_contract.calls import selected_calls
from ytc_contract.messages import (
    MODEL_TURNS,
    REHEARSAL_PREFIX,
    Brief,
    Failed,
    Finished,
    Ghost,
    GhostRequest,
    KeeperReply,
    ModelAnswer,
    ModelCall,
    clip_text,
)

from keeper.application.answer_ghost import AnswerGhost
from keeper.application.errors import ModelUnavailable, warn_attempt
from keeper.application.personas import BELIEVER
from keeper.application.ports import (
    DreamRecorder,
    Event,
    EventSink,
    Future,
    FutureStatus,
    GhostFleet,
    LanguageModel,
    Line,
    StartedRun,
)
from keeper.domain.choices import Choice
from keeper.domain.effects import Journal
from keeper.domain.judge import judge
from keeper.domain.prophecy import executable, predictions

_GHOSTS: tuple[Ghost, ...] = ("past", "present", "future")
_REQUEST = TypeAdapter(GhostRequest)
OUT_OF_TURNS = f"The ghost used all {MODEL_TURNS} model answers."


async def _within_lifetime(
    work: Awaitable[tuple[FutureStatus, str]],
    sleep: Callable[[float], Awaitable[None]],
) -> tuple[FutureStatus, str]:
    life = asyncio.ensure_future(work)
    deadline = asyncio.ensure_future(sleep(180))
    try:
        done, _ = await asyncio.wait((life, deadline), return_when=asyncio.FIRST_COMPLETED)
        if deadline in done:
            await deadline
            return "failed", "The ghost reached its 180-second limit."
        return await life
    finally:
        life.cancel()
        deadline.cancel()
        await asyncio.gather(life, deadline, return_exceptions=True)


class LiveFutures:
    def __init__(
        self,
        fleet: GhostFleet,
        model: LanguageModel,
        answer: AnswerGhost,
        repository: DreamRecorder,
        events: EventSink,
        allowed: frozenset[str],
        sleep: Callable[[float], Awaitable[None]],
        *,
        name_inboxes: Callable[[str], str] = str,
    ) -> None:
        self.fleet = fleet
        self.model = model
        self.answer = answer
        self.repository = repository
        self.events = events
        self.allowed = allowed
        self.sleep = sleep
        self.name_inboxes = name_inboxes

    async def __call__(
        self,
        run: StartedRun,
        personas: Mapping[Ghost, str],
        choices: tuple[Choice, ...] = (),
        owner_name: str | None = None,
    ) -> tuple[Future, ...]:
        try:
            async with asyncio.TaskGroup() as group:
                lives = [
                    group.create_task(self._one(run, ghost, personas[ghost], choices, owner_name)) for ghost in _GHOSTS
                ]
            futures = tuple(life.result() for life in lives)
            status = "ready" if any(f.status == "finished" for f in futures) else "failed"
            await self.repository.finish_run(run.id, status)
        except BaseException:
            await self.repository.finish_run(run.id, "failed")
            raise
        finally:
            await self.events.publish(run.id, Event("run.finished"))
        return futures

    async def rehearse(self, run: StartedRun, owner_name: str) -> Future:
        return await self._one(run, "present", BELIEVER, (), owner_name, rehearsal=True)

    async def _model_answer(self, run_id: str, ghost: Ghost, call: ModelCall) -> ModelAnswer:
        await self.events.publish(run_id, Event("ghost.thinking", ghost))
        text, calls = await self.model.chat(call.messages, call.tools)
        return ModelAnswer(seq=call.seq, text=text, tool_calls=calls)

    async def _one(
        self,
        run: StartedRun,
        ghost: Ghost,
        persona: str,
        choices: tuple[Choice, ...],
        owner_name: str | None,
        *,
        rehearsal: bool = False,
    ) -> Future:
        journal = Journal()
        lines: list[Line] = []
        world = run.world
        # Keep the private link out of the protocol and event UIDs. Present's rehearsal needs a separate outbox.
        prefix = "ytc-believer:" if rehearsal else "ytc-life:"
        life_id = sha256((prefix + run.id).encode()).hexdigest()[:32]
        errand = REHEARSAL_PREFIX + run.errand if rehearsal else run.errand

        async def record(line: Line, effect_id: str | None = None) -> None:
            lines.append(line)
            await self.events.publish(
                run.id, Event("ghost.effect" if effect_id else "ghost.step", ghost, line, effect_id)
            )

        async def converse() -> tuple[FutureStatus, str]:
            nonlocal journal
            brief = Brief(
                run_id=life_id,
                ghost=ghost,
                persona=persona,
                errand=errand,
                owner=owner_name or world.owner,
                now=world.now,
                zone=getattr(world.now.tzinfo, "key", None),
            )
            await self.fleet.reset(ghost)
            await self.fleet.begin(ghost, brief)
            after = 0
            answers = 0
            while True:
                # A peer that always has a packet ready must still yield to cancellation and the other lives.
                await asyncio.sleep(0)
                packet = await self.fleet.next(ghost, life_id, after)
                if packet is None:
                    continue
                request = _REQUEST.validate_python(packet)
                if request.seq != after + 1:
                    return "failed", "The ghost sent a request out of sequence."
                if isinstance(request, Finished):
                    return "finished", request.summary
                if isinstance(request, Failed):
                    return "failed", request.reason
                reply: KeeperReply
                if isinstance(request, ModelCall):
                    if answers == MODEL_TURNS:
                        return "failed", OUT_OF_TURNS
                    try:
                        reply = await self._model_answer(run.id, ghost, request)
                    except ModelUnavailable as error:
                        warn_attempt(run.id, f"{ghost} model", error)
                        reply = await self._model_answer(run.id, ghost, request)
                    answers += 1
                    if reply.tool_calls and reply.text.strip():
                        await record(Line("thought", clip_text(self.name_inboxes(reply.text), 300)))
                    await self.fleet.reply(ghost, life_id, reply)
                    kept, _ = selected_calls(reply.tool_calls, last_turn=answers == MODEL_TURNS)
                    for call in kept:
                        if call.name == "run":
                            try:
                                command = RunCommand.model_validate(call.arguments).command
                            except ValidationError:
                                continue
                            detail = clip_text(self.name_inboxes(command), 2000)
                            await record(Line("computer", "Sent a command to its own computer", detail))
                else:
                    journal, reply, effect, text = await self.answer(
                        world,
                        journal,
                        request,
                        run_id=life_id,
                        ghost=ghost,
                        errand=run.errand,
                        choices=choices,
                        owner_name=owner_name or world.owner,
                    )
                    text = self.name_inboxes(text)
                    if effect:
                        await record(Line("effect", text), effect.id)
                    else:
                        await record(Line("read" if reply.ok else "refused", text))
                    await self.fleet.reply(ghost, life_id, reply)
                after = request.seq

        try:
            status, summary = await _within_lifetime(converse(), self.sleep)
        except ModelUnavailable as error:
            warn_attempt(run.id, f"{ghost} model", error)
            status, summary = "failed", "The model was unavailable on both attempts."
        except ValidationError as error:
            warn_attempt(run.id, f"{ghost} request", error)
            status, summary = "failed", "The ghost sent a request outside the protocol."
        except Exception as error:
            warn_attempt(run.id, f"{ghost} life", error)
            status, summary = "failed", f"The life stopped with {type(error).__name__}."

        effects = () if rehearsal else executable(world, journal)
        future = Future(
            ghost=ghost,
            status=status,
            effects=journal.effects,
            executable=effects,
            verdict=judge(world, journal, self.allowed),
            summary=self.name_inboxes(summary),
            lines=tuple(lines),
            fingerprint=world.fingerprint(),
            predictions=() if rehearsal else predictions(effects),
            seed_events=world.events,
        )
        if rehearsal:
            return future
        await self.repository.save_future(run.id, future)
        await self.events.publish(run.id, Event("ghost." + future.status, ghost, Line("thought", future.summary)))
        return future
