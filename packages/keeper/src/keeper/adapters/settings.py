import json
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from ytc_contract.messages import Ghost

from keeper.adapters.demo import SeedWorld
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
    book_folder: str = "Book of Futures"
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
    client_address_header: str = Field(default="", pattern=r"^[a-zA-Z0-9_-]*$")
    public_url: str = ""
    starts_per_visitor: int = Field(default=8, gt=0)
    choices_per_visitor: int = Field(default=4, gt=0)
    starts_per_day: int = Field(default=40, gt=0)
    choices_per_day: int = Field(default=10, gt=0)
    code_url: str = ""
    limits_url: str = ""
    learn_from_choices: bool = False

    @property
    def addresses(self) -> dict[str, str]:
        return {"owner": self.owner_address, "family": self.family_address, "work": self.work_address}

    @property
    def model_name(self) -> str:
        return self.model or ("deepseek-v4.1-flash:cloud" if self.world == "demo" else "deepseek-v4.1-flash")

    @property
    def urls(self) -> dict[Ghost, str]:
        return {"past": self.past_url, "present": self.present_url, "future": self.future_url}

    @property
    def excluded_folder(self) -> str | None:
        if self.runs_folder == "in_place" and self.book_folder.casefold().startswith(
            self.world_folder.casefold() + "/"
        ):
            return self.book_folder.split("/")[-1]
        return None

    @model_validator(mode="after")
    def check_world(self) -> Self:
        if self.public_url:
            url = urlsplit(self.public_url)
            if (
                url.scheme not in {"https", "http"}
                or not url.hostname
                or url.username is not None
                or url.query
                or url.fragment
                or url.path not in ("", "/")
                or any(c.isspace() for c in self.public_url)
            ):
                raise ValueError("YTC_PUBLIC_URL must be an absolute home page URL.")
        check_path(self.book_folder)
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
            book = self.book_folder.casefold() + "/"
            if self.runs_folder != "in_place" and (book.startswith(runs) or runs.startswith(book)):
                raise ValueError("The book must stay outside the runs folder.")
            if world.startswith(book) or (
                book.startswith(world) and (not self.excluded_folder or book.count("/") != world.count("/") + 1)
            ):
                raise ValueError("Keep the book outside the world or in a dedicated top-level folder for in_place.")
        return self


STATE = Path("/home/sprite/ytc/state")


def connected_settings(path: Path = STATE / "settings.json") -> Settings:
    values = json.loads(path.read_bytes())
    book = values.pop("address_book")
    for role, logical in Settings().addresses.items():
        (real,) = (real for real, alias in book.items() if alias == logical)
        values[role + "_inbox"] = real
    return Settings.model_validate(values)


def connector_url(settings: Settings, provider: str, identifier: str) -> str:
    from urllib.parse import quote

    return f"{settings.gateway_url.rstrip('/')}/{provider}/{quote(identifier, safe='')}"


def connectors(catalog: dict[str, Any]) -> dict[str, str]:
    result = {}
    for provider in ("agentmail", "box", "ollama"):
        matches = [c["id"] for c in catalog["connections"] if c["provider"] == provider]
        if len(matches) != 1 or not isinstance(matches[0], str) or not matches[0]:
            raise ValueError(f"Expected one connected {provider} connector.")
        result[provider + "_connector"] = matches[0]
    return result


def configuration(catalog: dict[str, Any], boxes: list[dict[str, Any]], root: Path, state: Path) -> bytes:
    if len(boxes) != 3 or len({b["inbox_id"] for b in boxes}) != 3:
        raise ValueError("Expected three inboxes.")
    roles = {"Family": "family", "Work": "work"}
    addresses = Settings().addresses
    book = {b["inbox_id"]: addresses[roles.get(b.get("display_name"), "owner")] for b in boxes}
    if set(book.values()) != set(addresses.values()):
        raise ValueError("Expected Family, Work and the owner.")
    seed = SeedWorld.model_validate_json((root / "world.json").read_bytes())
    data: dict[str, object] = {
        **connectors(catalog),
        "world": "connected",
        "demo_root": str(root.resolve()),
        "address_book": book,
        "database": str(state / "keeper.sqlite"),
        "story_file": str(state / "story.json"),
        "owner_name": seed.owner,
        "zone": seed.zone,
        "now": seed.now.isoformat(),
        "stop": "sprite",
        "world_folder": "Yet to Come/World",
        "runs_folder": "Yet to Come/Runs",
    }
    for ghost in ("past", "present", "future"):
        data[ghost + "_sprite"] = "ytc-ghost-" + ghost
        data[ghost + "_url"] = f"http://ghost--ytc-ghost-{ghost}.sprite.internal"
    return json.dumps(data, sort_keys=True).encode()
