from pathlib import Path
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from ytc_contract.messages import Ghost

from keeper.domain.world import bare_address, check_path


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="YTC_", extra="forbid", hide_input_in_errors=True)
    world: Literal["demo", "connected"] = "demo"
    demo_root: Path = Path("demo")
    owner_name: str | None = None
    gateway_url: str = "http://sprite.internal/v1/gateway"
    agentmail_connector: str = ""
    box_connector: str = ""
    ollama_connector: str = ""
    owner_inbox: str = Field(default="", repr=False)
    family_inbox: str = Field(default="", repr=False)
    work_inbox: str = Field(default="", repr=False)
    owner_address: str = "noa@owner.example"
    family_address: str = "family@home.example"
    work_address: str = "sam@work.example"
    world_folder: str = ""
    runs_folder: str = ""
    story_file: Path | None = None
    now: AwareDatetime | None = None
    zone: str | None = None
    model: str | None = None
    ollama_url: str | None = None
    past_url: str = "http://127.0.0.1:8101"
    present_url: str = "http://127.0.0.1:8102"
    future_url: str = "http://127.0.0.1:8103"
    stop: Literal["sprite", "none"] = "none"
    past_sprite: str = "past"
    present_sprite: str = "present"
    future_sprite: str = "future"
    database: str = Field(default_factory=lambda data: "demo.sqlite" if data["world"] == "demo" else "keeper.sqlite")
    daily_runs: int = Field(default=40, gt=0)
    daily_choices: int = Field(default=10, gt=0)
    learn_from_choices: bool = False

    @property
    def addresses(self) -> dict[str, str]:
        return {"owner": self.owner_address, "family": self.family_address, "work": self.work_address}

    @property
    def urls(self) -> dict[Ghost, str]:
        return {"past": self.past_url, "present": self.present_url, "future": self.future_url}

    @model_validator(mode="after")
    def check_world(self) -> Self:
        if self.zone:
            try:
                ZoneInfo(self.zone)
            except ZoneInfoNotFoundError:
                raise ValueError("YTC_ZONE needs an IANA time zone name.") from None
        if self.owner_name is not None and not self.owner_name.strip():
            raise ValueError("YTC_OWNER_NAME needs the owner's name.")
        if len({bare_address(a) for a in self.addresses.values()}) != 3:
            raise ValueError("The logical addresses must be distinct.")
        if self.world == "connected":
            required = (
                "agentmail_connector",
                "box_connector",
                "ollama_connector",
                "owner_inbox",
                "family_inbox",
                "work_inbox",
                "world_folder",
                "runs_folder",
                "now",
                "zone",
                "owner_name",
            )
            missing = [key for key in required if not getattr(self, key)]
            if self.runs_folder != "in_place" and not self.story_file:
                missing.append("story_file")
            if missing:
                raise ValueError("Missing connected settings: " + ", ".join("YTC_" + key.upper() for key in missing))
            if len({bare_address(a) for a in (self.owner_inbox, self.family_inbox, self.work_inbox)}) != 3:
                raise ValueError("The three inboxes must be distinct.")
            check_path(self.world_folder)
            check_path(self.runs_folder)
            world, runs = self.world_folder.casefold() + "/", self.runs_folder.casefold() + "/"
            if self.runs_folder != "in_place" and (world.startswith(runs) or runs.startswith(world)):
                raise ValueError("world_folder and runs_folder must be separate trees.")
        return self
