from collections.abc import Callable

from pydantic import TypeAdapter, ValidationError
from ytc_contract.messages import RunId

from keeper.application.errors import ChapterNameTaken, current_run, warn_attempt
from keeper.application.load_world import LoadWorld, check_letter
from keeper.application.ports import RunRepository, StartedRun


class StartRun:
    def __init__(self, repository: RunRepository, load: LoadWorld, new_id: Callable[[], str]) -> None:
        """new_id must supply unpredictable, unique lowercase alphanumeric ids."""
        self.repository = repository
        self.load = load
        self.new_id = new_id

    async def __call__(self, errand: str, letter: str | None = None, visitor: bytes | None = None) -> StartedRun:
        if not isinstance(errand, str) or not 1 <= len(errand) <= 300:
            raise ValueError("An errand must contain 1 to 300 characters.")
        check_letter(letter)
        for _ in range(4):
            try:
                run_id = TypeAdapter(RunId).validate_python(self.new_id())
                await self.repository.create_run(run_id, errand, letter, visitor)
            except ValidationError:
                raise ValueError("A run id must contain only lowercase ASCII letters and digits.") from None
            except ChapterNameTaken:
                continue
            break
        else:
            raise ValueError("Could not reserve a unique chapter name.")
        try:
            with current_run.set(run_id):
                world = await self.load(letter)
        except BaseException as error:
            if isinstance(error, Exception):
                warn_attempt(run_id, "load world", error)
            await self.repository.finish_run(run_id, "failed")
            raise
        return StartedRun(run_id, errand, world)
