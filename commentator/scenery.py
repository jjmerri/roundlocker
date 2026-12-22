"""Stock calls for scenery identified by the first contact in GSPro's round file."""
import logging
from functools import cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError

from . import round_file
from .course_card import CourseCard


class Target(BaseModel, extra="forbid", allow_inf_nan=False):
    courses: list[str] = Field(min_length=1)
    hole: int = Field(gt=0)
    material: int
    min_version: int | None = Field(default=None, gt=0)
    boxes: list[tuple[round_file.Point, round_file.Point]] = Field(min_length=1)

    def matches(self, track: round_file.Track, course: str | None, version: int | None) -> bool:
        if track.hole != self.hole or track.landed_code != self.material or track.land is None:
            return False
        if self.min_version is not None and (version is None or version < self.min_version):
            return False
        # The file's key is required. A known booth course must agree, even on a first visit.
        if not any(round_file.folder_is(track.course_key, key) for key in self.courses):
            return False
        if course and not any(round_file.folder_is(course, key) for key in self.courses):
            return False
        return any(all(lo <= x <= hi for lo, x, hi in zip(lower, track.land, upper))
                   for lower, upper in self.boxes)


class Event(BaseModel, extra="forbid"):
    targets: list[Target] = Field(min_length=1)
    lines: dict[str, list[str]]


class Scenery(BaseModel, extra="forbid"):
    version: Literal[1]
    events: dict[str, Event]


@cache
def _events() -> dict[str, Event]:
    path = Path(__file__).with_name("scenery.yaml")
    try:
        return Scenery.model_validate(yaml.safe_load(path.read_text(encoding="utf-8"))).events
    except (OSError, UnicodeError, yaml.YAMLError, ValidationError) as e:
        logging.getLogger(__name__).warning("Scenery calls disabled: couldn't load %s: %s", path, e)
        return {}


def contact(track: round_file.Track | None, course: str | None = None, card: CourseCard | None = None) -> str | None:
    if track is None or track.putt or track.land is None or track.landed_code is None or not track.course_key:
        return None
    version = card.version if card and not card.name_unsure and round_file.folder_is(track.course_key, card.folder) else None
    for name, event in _events().items():
        if any(t.matches(track, course, version) for t in event.targets):
            return name
    return None


def calls(name: str, language: str) -> list[str]:
    return _events()[name].lines.get(language, [])
