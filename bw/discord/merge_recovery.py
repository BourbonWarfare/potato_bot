"""Save a missed merge for the next staff /process_pending run."""

import argparse

from bw.discord.api import queue_reconciliation
from bw.missions.types import MissionUuid
from bw.state import State


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('server')
    parser.add_argument('mission_uuid', type=MissionUuid)
    args = parser.parse_args()
    queue_reconciliation(State.state, args.server, args.mission_uuid)
    print(f'Queued {args.server}/{args.mission_uuid}. Run /process_pending in Discord to process it.')


if __name__ == '__main__':
    main()
