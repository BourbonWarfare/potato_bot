from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from bw.settings import GLOBAL_CONFIGURATION


def test__mission_forum_migration__isolates_legacy_and_scopes_new_ids(tmp_path, monkeypatch):
    path = tmp_path / 'bot.db'
    monkeypatch.setitem(GLOBAL_CONFIGURATION, 'db_driver', 'sqlite')
    monkeypatch.setitem(GLOBAL_CONFIGURATION, 'db_filepath', str(path))
    config = Config('alembic.ini')
    command.upgrade(config, '153c258211ac')
    uuid = uuid4().hex
    engine = create_engine(f'sqlite:///{path}')
    try:
        with engine.begin() as db:
            db.execute(text('INSERT INTO mission_forums (thread_id, mission_uuid) VALUES (10, :uuid)'), {'uuid': uuid})
        command.upgrade(config, 'af6d9b53ea12')
        with engine.begin() as db:
            db.execute(
                text('INSERT INTO mission_thread_jobs (server, mission_uuid, creation_started) VALUES (:server, :uuid, true)'),
                {'server': 'main', 'uuid': uuid},
            )
        command.upgrade(config, 'head')
        with engine.begin() as db:
            assert db.execute(text('SELECT thread_id, server FROM mission_forums')).one() == (10, None)
            insert = text('INSERT INTO mission_forums (thread_id, mission_uuid, server) VALUES (:thread, :uuid, :server)')
            db.execute(
                insert, [{'thread': 11, 'uuid': uuid, 'server': 'main'}, {'thread': 12, 'uuid': uuid, 'server': 'testing'}]
            )
            assert not inspect(db).has_table('mission_thread_jobs')
            assert {column['name'] for column in inspect(db).get_columns('mission_forums')} == {
                'id',
                'thread_id',
                'mission_uuid',
                'server',
            }
        for params in ({'thread': 13, 'uuid': uuid, 'server': 'main'}, {'thread': 11, 'uuid': uuid4().hex, 'server': 'testing'}):
            with pytest.raises(IntegrityError), engine.begin() as db:
                db.execute(insert, params)
        with engine.begin() as db:
            assert db.execute(text('SELECT thread_id, server FROM mission_forums ORDER BY thread_id')).all() == [
                (10, None),
                (11, 'main'),
                (12, 'testing'),
            ]
    finally:
        engine.dispose()
