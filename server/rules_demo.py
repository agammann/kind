"""Preview a rules-only invitation using a disposable fictional workspace."""
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfoNotFoundError

from .agent import prepare
from .store import Store


def main():
    with TemporaryDirectory() as directory:
        store = Store(str(Path(directory) / 'sample.sqlite3'))
        try:
            result = prepare(store, 's1', 'rules')
        except ZoneInfoNotFoundError:
            raise SystemExit('Time zone data is missing. Install tzdata in your Python environment and retry.') from None
        print(result['summary'])
        if result['invitation']:
            print('Draft only (nothing sent):', result['invitation']['message'])
            print('For approval, see "Run locally" in README.md and draft again in the dashboard.')
            print("Dashboard walkthrough (requires local setup)")
            print('https://github.com/agammann/kind#try-the-complete-workflow')


if __name__ == '__main__':
    main()
