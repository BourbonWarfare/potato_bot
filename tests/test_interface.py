# ruff: noqa: F401, F811

import datetime
import uuid
from contextlib import asynccontextmanager
from typing import Any

import aiohttp
import pytest

from bw.error import ResponseError
from bw.interface import BaseClient, User, UserClient, server_url
from bw.missions.types import IterationUuid, MissionUuid
from bw.session.oauth import BwSession, OAuthSession
from bw.session.types import OAuthRefreshToken, OAuthToken, SessionToken
from tests.fixtures.aiohttp_responses import FakeResponse, fake_aiohttp_session
from tests.fixtures.responses import (
    SAMPLE_ITERATION_UUID,
    SAMPLE_MISSION_UUID,
    sample_iteration_payload,
    sample_mission_payload,
)

AUTH_HEADER = {'Authorization': 'Bearer test-token'}


class StubClient(BaseClient):
    """Minimum-viable BaseClient: known auth_header and a backend_session that yields self."""

    def __init__(self, header: dict | None = None):
        self._header = header if header is not None else AUTH_HEADER

    @property
    def auth_header(self) -> dict:
        return self._header

    @asynccontextmanager
    async def backend_session(self, session=None):
        yield self


class RefreshingClient(BaseClient):
    def __init__(self):
        self.token = 'old-token'
        self.refreshes = 0

    @property
    def auth_header(self) -> dict[str, str]:
        return {'Authorization': f'Bearer {self.token}'}

    async def refresh_session(self):
        self.refreshes += 1
        self.token = 'new-token'


class SequentialSession:
    def __init__(self, responses: list[FakeResponse]):
        self.responses = responses
        self.calls: list[dict[str, Any]] = []
        self.init_headers: dict[str, str] = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url: str, **kwargs):
        self.calls.append({'method': 'GET', 'url': url, **kwargs})
        return self.responses.pop(0)


@pytest.fixture
def patched_port(mocker):
    from bw.environment import ENVIRONMENT

    mocker.patch.object(ENVIRONMENT, 'backend_port', return_value=8080)


@pytest.mark.asyncio
async def test__server_url__uses_configured_backend_address_and_port(mocker):
    from bw.environment import ENVIRONMENT

    mocker.patch.object(ENVIRONMENT, 'backend_address', return_value='backend.example.test')
    mocker.patch.object(ENVIRONMENT, 'backend_port', return_value=1234)

    assert server_url('/api/v1/healthcheck') == 'http://backend.example.test:1234/api/v1/healthcheck'


@pytest.mark.asyncio
async def test__user__publish_realtime_event__posts_authenticated_request(patched_port, fake_aiohttp_session):
    session = fake_aiohttp_session(FakeResponse(status=201))

    await User(StubClient()).publish_realtime_event('remote_admin:notify', {'message': 'Hello'})

    (call,) = session.calls
    assert call['method'] == 'POST'
    assert call['url'].endswith('/api/v1/realtime/')
    assert call['headers'] == AUTH_HEADER
    assert call['json'] == {'event': 'remote_admin:notify', 'arguments': {'message': 'Hello'}}


@pytest.mark.asyncio
async def test__user__iteration_information__refreshes_and_retries_once_after_unauthorized(
    patched_port, mocker, sample_iteration_payload
):
    client = RefreshingClient()
    session = SequentialSession([FakeResponse(status=401), FakeResponse(payload=sample_iteration_payload)])

    def constructor(*args, headers=None, **kwargs):
        session.init_headers = headers or {}
        return session

    mocker.patch('aiohttp.ClientSession', side_effect=constructor)

    result = await User(client).iteration_information(IterationUuid(SAMPLE_ITERATION_UUID))

    assert result.iteration == 7
    assert client.refreshes == 1
    assert [call['headers'] for call in session.calls] == [
        {'Authorization': 'Bearer old-token'},
        {'Authorization': 'Bearer new-token'},
    ]


@pytest.mark.asyncio
async def test__user__iteration_information__parses_full_payload(patched_port, fake_aiohttp_session, sample_iteration_payload):
    fake_aiohttp_session(FakeResponse(payload=sample_iteration_payload))

    result = await User(StubClient()).iteration_information(IterationUuid(SAMPLE_ITERATION_UUID))

    assert result.iteration == 7
    assert result.bwmf_version == '1.0.0'
    assert result.changelog == {'description': 'Fixed briefing typo'}
    assert result.mission.title == 'tcvm_coop_20'
    assert result.mission.mission_type.name == 'Co-Op'
    assert result.mission.mission_type.signoffs_required == 1


@pytest.mark.asyncio
async def test__user__iteration_information__sends_auth_header(patched_port, fake_aiohttp_session, sample_iteration_payload):
    session = fake_aiohttp_session(FakeResponse(payload=sample_iteration_payload))

    await User(StubClient()).iteration_information(IterationUuid(SAMPLE_ITERATION_UUID))

    assert session.init_headers == AUTH_HEADER
    assert session.calls[0]['headers'] == AUTH_HEADER


@pytest.mark.asyncio
async def test__user__iteration_information__url_includes_iteration_uuid(
    patched_port, fake_aiohttp_session, sample_iteration_payload
):
    session = fake_aiohttp_session(FakeResponse(payload=sample_iteration_payload))

    await User(StubClient()).iteration_information(IterationUuid(SAMPLE_ITERATION_UUID))

    assert str(SAMPLE_ITERATION_UUID) in session.calls[0]['url']


@pytest.mark.asyncio
async def test__user__iteration_information__non_200_raises(patched_port, fake_aiohttp_session):
    fake_aiohttp_session(FakeResponse(status=404))

    with pytest.raises(aiohttp.ClientResponseError):
        await User(StubClient()).iteration_information(IterationUuid(SAMPLE_ITERATION_UUID))


@pytest.mark.asyncio
async def test__user__mission_information__parses_payload(patched_port, fake_aiohttp_session, sample_mission_payload):
    fake_aiohttp_session(FakeResponse(payload=sample_mission_payload))

    result = await User(StubClient()).mission_information(MissionUuid(SAMPLE_MISSION_UUID))

    assert result.title == 'tcvm_coop_20'
    assert result.server == 'main'
    assert result.author_name == 'tcvm'
    assert result.mission_type.name == 'Co-Op'


@pytest.mark.asyncio
async def test__user__mission_information__sends_auth_header(patched_port, fake_aiohttp_session, sample_mission_payload):
    session = fake_aiohttp_session(FakeResponse(payload=sample_mission_payload))

    await User(StubClient()).mission_information(MissionUuid(SAMPLE_MISSION_UUID))

    assert session.init_headers == AUTH_HEADER
    assert session.calls[0]['headers'] == AUTH_HEADER


@pytest.mark.asyncio
async def test__user__mission_information__non_200_raises(patched_port, fake_aiohttp_session):
    fake_aiohttp_session(FakeResponse(status=500))

    with pytest.raises(aiohttp.ClientResponseError):
        await User(StubClient()).mission_information(MissionUuid(SAMPLE_MISSION_UUID))


@pytest.fixture
def signed_in():
    expiry = datetime.datetime.fromisoformat('2099-01-01T00:00:00')
    return UserClient(
        BwSession(SessionToken('invoker-token'), expiry), OAuthSession(OAuthToken('oauth'), OAuthRefreshToken('refresh'), expiry)
    )


@pytest.mark.asyncio
async def test__mission_merge__sends_ordered_uuids_with_user_bearer(patched_port, fake_aiohttp_session, signed_in):
    first, second, canonical = [MissionUuid(uuid.uuid4()) for _ in range(3)]
    response = {
        'server': 'testing',
        'mission_uuid': str(canonical),
        'primary_mission_uuid': str(first),
        'source_mission_uuids': [str(first), str(second)],
        'iteration_count': 1,
        'iterations': [
            {
                'source_mission_uuid': str(second),
                'iteration_uuid': str(SAMPLE_ITERATION_UUID),
                'old_iteration': 3,
                'new_iteration': 1,
            }
        ],
    }
    session = fake_aiohttp_session(FakeResponse(response, status=201))
    result = await User(signed_in).merge_missions('testing', [first, second])
    (call,) = session.calls
    assert call['method'] == 'POST' and call['url'].endswith('/api/v1/missions/merge')
    assert call['headers'] == {'Authorization': 'Bearer invoker-token'} and not call['allow_redirects']
    assert call['json'] == {'server': 'testing', 'source_mission_uuids': [str(first), str(second)]}
    assert result.mission_uuid == canonical and result.iterations[0].source_mission_uuid == second
    assert result.iterations[0].iteration_uuid == SAMPLE_ITERATION_UUID
    with pytest.raises(TypeError):
        await User(StubClient()).merge_missions('testing', [first, second])
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test__mission_merge__does_not_retry_unauthorized(patched_port, fake_aiohttp_session, signed_in, mocker):
    session = fake_aiohttp_session(FakeResponse(status=401))
    refresh = mocker.patch.object(signed_in, 'refresh_session')
    with pytest.raises(ResponseError) as err:
        await User(signed_in).merge_missions('main', [MissionUuid(uuid.uuid4()), MissionUuid(uuid.uuid4())])
    assert err.value.exception.status == 401
    assert len(session.calls) == 1
    refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test__mission_merge_available__checks_options_without_post(patched_port, fake_aiohttp_session, signed_in):
    available = fake_aiohttp_session(FakeResponse(headers={'Allow': 'OPTIONS, POST'}))
    assert await User(signed_in).mission_merge_available()
    assert [call['method'] for call in available.calls] == ['OPTIONS']


@pytest.mark.asyncio
async def test__merge_candidates__uses_user_session_and_first_uuid(patched_port, fake_aiohttp_session, signed_in):
    first, second = [MissionUuid(uuid.uuid4()) for _ in range(2)]
    session = fake_aiohttp_session(
        FakeResponse(
            {
                'missions': [
                    {'mission_uuid': str(second), 'title': 'Night Raid', 'creation_date': '2026-01-01T12:00:00'},
                ]
            }
        )
    )
    (entry,) = await User(signed_in).merge_candidates('main', 'nigt raid', first=first)
    assert entry.mission_uuid == second and entry.creation_date.year == 2026
    (call,) = session.calls
    assert call['url'].endswith('/api/v1/missions/merge-candidates')
    assert call['params'] == {'server': 'main', 'q': 'nigt raid', 'first_mission_uuid': str(first)}
    assert call['headers'] == {'Authorization': 'Bearer invoker-token'}


@pytest.mark.asyncio
async def test__merge_lineage__parses_bot_read_with_server_scope(patched_port, fake_aiohttp_session):
    old, canonical = [MissionUuid(uuid.uuid4()) for _ in range(2)]
    session = fake_aiohttp_session(
        FakeResponse(
            {
                'server': 'testing',
                'mission_uuid': str(canonical),
                'primary_mission_uuid': str(old),
                'retired_mission_uuids': [str(old)],
            }
        )
    )
    result = await User(StubClient()).merge_lineage('testing', old)
    assert result.mission_uuid == canonical and result.retired_mission_uuids == [old] and result.primary_mission_uuid == old
    (call,) = session.calls
    assert call['params'] == {'server': 'testing'}
    assert call['url'].endswith(f'/api/v1/missions/mission/{old}/merge-lineage')


@pytest.mark.asyncio
async def test__mission_information__sends_server_when_requested(patched_port, fake_aiohttp_session, sample_mission_payload):
    session = fake_aiohttp_session(FakeResponse(sample_mission_payload))
    await User(StubClient()).mission_information(MissionUuid(SAMPLE_MISSION_UUID), server='main')
    assert session.calls[0]['params'] == {'server': 'main'}
