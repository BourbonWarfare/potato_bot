import pytest

from bw.commands.modals.staff import UpdateButton, UpdateModView


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('details', 'expected', 'has_button'),
    [
        ({}, (), True),
        (
            {'affected_servers': ['training', 'main'], 'auto_update': 'updated'},
            ('**Affected servers:** training, main', 'Mod updated automatically.'),
            False,
        ),
        (
            {'affected_servers': ['main'], 'auto_update': 'deferred'},
            ('**Affected servers:** main', 'Automatic update deferred.'),
            True,
        ),
        (
            {'affected_servers': ['main'], 'auto_update': 'not_updated'},
            ('**Affected servers:** main', 'No update was available on recheck.'),
            False,
        ),
        (
            {'affected_servers': ['main'], 'auto_update': 'failed'},
            ('**Affected servers:** main', 'Automatic update could not be confirmed.'),
            True,
        ),
        ({'affected_servers': [], 'auto_update': 'deferred'}, ('**Affected servers:** None',), True),
        ({'affected_servers': None, 'auto_update': 'deferred'}, ('**Affected servers:** Unknown',), True),
    ],
)
async def test__update_mod_view__displays_affected_servers_and_update_outcome(details, expected, has_button):
    mod = {
        'title': 'ACE3',
        'workshop_id': '463939057',
        'preview_url': 'https://example.com/preview.png',
        'file_size_bytes': 500,
    }
    view = UpdateModView(mod=mod | details)

    assert '**ACE3** has updated.' in view.text.content
    assert 'https://steamcommunity.com/sharedfiles/filedetails/?id=463939057' in view.text.content
    assert '**500 bytes**' in view.text.content
    for text in expected:
        assert text in view.text.content
    if not details:
        assert 'Affected servers:' not in view.text.content
    assert any(isinstance(item, UpdateButton) for item in view.walk_children()) is has_button
