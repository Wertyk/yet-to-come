import asyncio
from collections.abc import Awaitable, Callable, Mapping

from pydantic import TypeAdapter, ValidationError
from ytc_contract.messages import (
    Brief,
    Failed,
    Finished,
    Ghost,
    GhostRequest,
    KeeperReply,
    ModelAnswer,
    ModelCall,
)

from keeper.application.answer_ghost import AnswerGhost
from keeper.application.errors import ModelUnavailable
from keeper.application.ports import (
    DreamRecorder,
    Event,
    EventSink,
    Future,
    FutureStatus,
    GhostFleet,
    LanguageModel,
    StartedRun,
)
from keeper.domain.effects import Journal
from keeper.domain.judge import judge
from keeper.domain.prophecy import executable, predictions

_GHOSTS: tuple[Ghost, ...] = ("past", "present", "future")
_REQUEST = TypeAdapter(GhostRequest)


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
    ) -> None:
        self.fleet = fleet
        self.model = model
        self.answer = answer
        self.repository = repository
        self.events = events
        self.allowed = allowed
        self.sleep = sleep

    async def __call__(self, run: StartedRun, personas: Mapping[Ghost, str]) -> tuple[Future, ...]:
        try:
            async with asyncio.TaskGroup() as group:
                lives = [group.create_task(self._one(run, ghost, personas[ghost])) for ghost in _GHOSTS]
            futures = tuple(life.result() for life in lives)
            status = "ready" if any(f.status == "finished" for f in futures) else "failed"
            await self.repository.finish_run(run.id, status)
        except BaseException:
            await self.repository.finish_run(run.id, "failed")
            raise
        return futures

    async def _model_answer(self, call: ModelCall) -> ModelAnswer:
        text, calls = await self.model.chat(call.messages, call.tools)
        return ModelAnswer(seq=call.seq, text=text, tool_calls=calls)

    async def _one(self, run: StartedRun, ghost: Ghost, persona: str) -> Future:
        journal = Journal()
        lines: list[str] = []
        world = run.world

        async def converse() -> tuple[FutureStatus, str]:
            nonlocal journal
            brief = Brief(
                run_id=run.id, ghost=ghost, persona=persona, errand=run.errand, owner=world.owner, now=world.now
            )
            await self.fleet.reset(ghost)
            await self.fleet.begin(ghost, brief)
            after = 0
            model_requests = 0
            attempts_left = 14
            while True:
                # A peer that always has a packet ready must still yield to cancellation and the other lives.
                await asyncio.sleep(0)
                packet = await self.fleet.next(ghost, run.id, after)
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
                effect = None
                if isinstance(request, ModelCall):
                    model_requests += 1
                    if model_requests > 15:
                        return "failed", "The ghost kept asking the model after its last turn."
                    if attempts_left == 0:
                        reply = ModelAnswer(
                            seq=request.seq, text="Finish now with the summary of your work.", tool_calls=[]
                        )
                        line = "Reached the model limit and was asked to finish."
                    else:
                        attempts_left -= 1
                        try:
                            reply = await self._model_answer(request)
                        except ModelUnavailable:
                            if attempts_left == 0:
                                return "failed", "The model was unavailable on the last of 14 allowed calls."
                            attempts_left -= 1
                            reply = await self._model_answer(request)
                        line = "Consulted the model."
                else:
                    journal, reply, effect, line = await self.answer(
                        world, journal, request, run_id=run.id, ghost=ghost
                    )
                lines.append(line)
                event = Event("ghost.effect", ghost, line, effect.id) if effect else Event("ghost.step", ghost, line)
                await self.events.publish(run.id, event)
                await self.fleet.reply(ghost, run.id, reply)
                after = request.seq

        try:
            status, summary = await _within_lifetime(converse(), self.sleep)
        except ModelUnavailable:
            status, summary = "failed", "The model was unavailable on both attempts."
        except ValidationError:
            status, summary = "failed", "The ghost sent a request outside the protocol."
        except Exception as error:
            status, summary = "failed", f"The life stopped with {type(error).__name__}."

        effects = executable(world, journal)
        future = Future(
            ghost=ghost,
            status=status,
            effects=journal.effects,
            executable=effects,
            verdict=judge(world, journal, self.allowed),
            summary=summary,
            lines=tuple(lines),
            fingerprint=world.fingerprint(),
            predictions=predictions(effects),
            seed_events=world.events,
        )
        await self.repository.save_future(run.id, future)
        await self.events.publish(run.id, Event("ghost." + future.status, ghost, future.summary))
        return future
