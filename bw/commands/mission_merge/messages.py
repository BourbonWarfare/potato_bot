from urllib.parse import urlencode, urljoin

from aiohttp import ClientResponseError

from bw.environment import ENVIRONMENT
from bw.interface import server_url
from bw.missions.types import MissionUuid

MERGE_UNAVAILABLE = 'Mission merging is not available right now. If this keeps happening, ask a moderator for help.'
SIGN_IN_AGAIN = 'Please run the command again to sign in.'
MERGE_UNCERTAIN = "I couldn't tell whether the missions were merged. Ask a moderator to check before trying again."
THREADS_PENDING = "The missions were merged. The Discord threads haven't all been updated yet."

_MESSAGES = {
    400: 'Check the server and choose two different missions.',
    401: f'Your sign-in expired. {SIGN_IN_AGAIN}',
    403: "You don't have permission to merge these missions. Ask a moderator if you think you should.",
    404: "I couldn't find one of those missions on that server. Choose the missions again.",
    409: "These missions can't be merged. Check that you picked the right ones, or ask a moderator for help.",
}
_CONFLICT_REASONS = {
    'Conflict: Only active missions can be merged': 'non-active source',
    'Conflict: Missions must have the same recorded uploader': 'different or missing uploader',
    'Conflict: Missions must have the same mission type': 'different mission types',
}


def merge_rejection(error: ClientResponseError, body: str = '') -> tuple[str, str] | None:
    """Return plain Discord copy and a safe log reason without forwarding the response body."""
    status = error.status
    content_type = error.headers.get('Content-Type', '') if error.headers else ''
    if status == 405 or status == 404 and 'text/html' in content_type:
        return MERGE_UNAVAILABLE, 'merge route unavailable'
    message = _MESSAGES.get(status)
    if message is None:
        return None
    reason = (
        _CONFLICT_REASONS.get(body.strip(), 'unspecified conflict')
        if status == 409
        else {
            400: 'invalid request',
            401: 'invalid user session',
            403: 'permission denied',
            404: 'source not found',
        }[status]
    )
    return message, reason


def mission_link(server: str, uuid: MissionUuid) -> str:
    path = f'/missions/{uuid}?{urlencode({"server": server})}'
    try:
        return urljoin(ENVIRONMENT.discord_oauth_redirect_uri(), path)
    except NotImplementedError:
        return server_url(path)
