"""SQLite connections must close even while callers retain references to them."""
import sqlite3

import pytest

from .store import Store


def assert_closed(connection):
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        connection.execute('SELECT 1')


def test_store_closes_owned_connections_and_rolls_back(tmp_path, monkeypatch):
    opened = []
    connect = Store.connect

    def tracked_connect(self):
        connection = connect(self)
        opened.append(connection)
        return connection

    monkeypatch.setattr(Store, 'connect', tracked_connect)
    store = Store(str(tmp_path / 'sample.sqlite3'))
    assert_closed(opened[-1])  # initialization

    original = store.read()['organization']
    assert_closed(opened[-1])  # read

    with store.transaction() as state:
        state['organization'] = 'Updated sample'
    assert_closed(opened[-1])  # committed transaction
    assert store.read()['organization'] == 'Updated sample'
    assert_closed(opened[-1])

    with pytest.raises(ValueError, match='abort'):
        with store.transaction() as state:
            state['organization'] = original
            raise ValueError('abort')
    assert_closed(opened[-1])  # rollback after caller error
    assert store.read()['organization'] == 'Updated sample'
    assert_closed(opened[-1])

    with pytest.raises(TypeError):
        with store.transaction() as state:
            state['organization'] = object()
    assert_closed(opened[-1])  # rollback after serialization error
    assert store.read()['organization'] == 'Updated sample'
    assert_closed(opened[-1])


def test_store_closes_connection_if_wal_setup_fails(tmp_path, monkeypatch):
    opened = []
    connect = sqlite3.connect

    class FailingPragma(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql.startswith('PRAGMA journal_mode'):
                raise sqlite3.OperationalError('WAL setup failed')
            return super().execute(sql, *args, **kwargs)

    def tracked_connect(*args, **kwargs):
        connection = connect(*args, factory=FailingPragma, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, 'connect', tracked_connect)
    with pytest.raises(sqlite3.OperationalError, match='WAL setup failed'):
        Store(str(tmp_path / 'sample.sqlite3'))
    assert_closed(opened[-1])
