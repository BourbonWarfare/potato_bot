import dataclasses
import datetime
import json
import typing
from dataclasses import dataclass
from typing import Any

from bw.missions.types import IterationUuid, MissionTypeTag, MissionUuid, UserUuid


@dataclass
class _CoerceFields:
    def __post_init__(self):
        hints = typing.get_type_hints(type(self))
        for field in dataclasses.fields(self):
            value = getattr(self, field.name)
            field_type = hints[field.name]
            check_type = typing.get_origin(field_type) or field_type

            if isinstance(value, check_type):
                continue

            if check_type is datetime.datetime and isinstance(value, str):
                value = datetime.datetime.fromisoformat(value)
            elif check_type is dict and isinstance(value, str):
                value = json.loads(value)
            elif dataclasses.is_dataclass(check_type) and isinstance(value, dict):
                value = check_type(**value)
            else:
                value = check_type(value)

            setattr(self, field.name, value)


@dataclass
class MissionUploadResponse(_CoerceFields):
    iteration_number: int
    min_players: int
    max_players: int
    desired_players: int
    safe_start_length: int
    mission_length: int


@dataclass
class MissionTypeResponse(_CoerceFields):
    name: str
    signoffs_required: int
    tag: MissionTypeTag


@dataclass
class MissionInformationResponse(_CoerceFields):
    uuid: MissionUuid
    server: str
    creation_date: datetime.datetime
    author_uuid: UserUuid
    author_name: str
    title: str
    map: str
    mission_type: MissionTypeResponse
    special_flags: dict[str, Any]


@dataclass
class IterationInformationResponse(_CoerceFields):
    uuid: IterationUuid
    mission: MissionInformationResponse
    min_player_count: int
    max_player_count: int
    desired_player_count: int
    safe_start_length: int
    mission_length: int
    upload_date: datetime.datetime
    filename: str
    bwmf_version: str
    iteration: int
    changelog: dict[str, str]


@dataclass
class MergeCandidate(_CoerceFields):
    mission_uuid: MissionUuid
    title: str
    creation_date: datetime.datetime


@dataclass
class MovedIteration(_CoerceFields):
    iteration_uuid: IterationUuid
    source_mission_uuid: MissionUuid
    old_iteration: int
    new_iteration: int


@dataclass
class MissionMergeResponse:
    server: str
    mission_uuid: MissionUuid
    primary_mission_uuid: MissionUuid
    source_mission_uuids: list[MissionUuid]
    iteration_count: int
    iterations: list[MovedIteration]


@dataclass
class MissionLineageResponse:
    server: str
    mission_uuid: MissionUuid
    primary_mission_uuid: MissionUuid | None
    retired_mission_uuids: list[MissionUuid]
