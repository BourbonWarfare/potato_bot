import uuid

from sqlalchemy import BigInteger, String, UniqueConstraint, Uuid, false
from sqlalchemy.orm import Mapped, mapped_column

from bw.discord.types import ForumId
from bw.models import Base


class MissionForum(Base):
    __tablename__ = 'mission_forums'

    id: Mapped[int] = mapped_column(primary_key=True)

    thread_id: Mapped[ForumId] = mapped_column(BigInteger, unique=True, nullable=False)
    mission_uuid: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    # NULL keeps old UUID-only mappings out of scoped lookups until verified.
    server: Mapped[str | None] = mapped_column(String(256))
    linked_to_thread_id: Mapped[int | None] = mapped_column(BigInteger)
    cleaned_for_thread_id: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (UniqueConstraint('server', 'mission_uuid', name='uq_mission_forums_server_uuid'),)


class MissionThreadJob(Base):
    __tablename__ = 'mission_thread_jobs'

    server: Mapped[str] = mapped_column(String(256), primary_key=True)
    mission_uuid: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    creation_started: Mapped[bool] = mapped_column(server_default=false())
