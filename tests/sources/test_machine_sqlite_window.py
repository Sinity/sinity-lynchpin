import sqlite3
from datetime import date

import pytest

from lynchpin.sources import machine, machine_schema as schema
from lynchpin.sources.machine_sqlite import connect_readonly, window_select


@pytest.mark.parametrize('index_kind', ['normal', 'missing', 'partial', 'wrong'])
@pytest.mark.parametrize('nullable', [False, True])
def test_window_select_preserves_rows_and_uses_bounded_index(index_kind, nullable):
    conn = sqlite3.connect(':memory:')
    nullability = '' if nullable else 'NOT NULL'
    conn.execute(f'CREATE TABLE sample(id INTEGER PRIMARY KEY, label TEXT {nullability}, observed_at TEXT)')
    if index_kind != 'missing':
        columns = 'observed_at,label' if index_kind == 'wrong' else 'label,observed_at'
        predicate = ' WHERE label IS NOT NULL' if index_kind == 'partial' else ''
        conn.execute(f'CREATE INDEX sample_label_time ON sample({columns}){predicate}')
    conn.executemany('INSERT INTO sample VALUES(?,?,?)', (
        (i, str(i % 10), str(i // 10).zfill(4)) for i in range(10000)
    ))
    if nullable:
        conn.execute("INSERT INTO sample VALUES(10000,NULL,'0999')")
    # Equal timestamps are separate native records.
    conn.execute("INSERT INTO sample VALUES(10001,'9','0999')")
    where = ['observed_at>=?', 'observed_at<?']
    sql = window_select(conn, table='sample', columns=['id', 'label', 'observed_at'],
                        where=where, order='observed_at,label,id', prefix='label',
                        index='sample_label_time')
    expected = conn.execute('SELECT * FROM sample WHERE observed_at>=? AND observed_at<? '
                            'ORDER BY observed_at,label,id', ('0990', '1000')).fetchall()
    assert conn.execute(sql, ('0990', '1000')).fetchall() == expected
    optimized = index_kind == 'normal' and not nullable
    assert ('WITH RECURSIVE' in sql) == optimized
    if optimized:
        plan = [row[3] for row in conn.execute('EXPLAIN QUERY PLAN ' + sql, ('0990', '1000'))]
        assert any('label=? AND observed_at>? AND observed_at<?' in line for line in plan)
        assert not any(line.startswith('SCAN sample') for line in plan)
    full = window_select(conn, table='sample', columns=['id', 'label', 'observed_at'],
                         where=[], order='observed_at,label,id', prefix='label',
                         index='sample_label_time')
    assert 'WITH RECURSIVE' not in full
    assert conn.execute(full).fetchall() == conn.execute(
        'SELECT * FROM sample ORDER BY observed_at,label,id').fetchall()


def test_window_select_empty_indexed_source():
    conn = sqlite3.connect(':memory:')
    conn.executescript('CREATE TABLE sample(label TEXT NOT NULL, observed_at TEXT); '
                      'CREATE INDEX sample_label_time ON sample(label,observed_at);')
    sql = window_select(conn, table='sample', columns=['label', 'observed_at'],
                        where=['observed_at>=?'], order='observed_at,label',
                        prefix='label', index='sample_label_time')
    assert conn.execute(sql, ('0990',)).fetchall() == []


def test_readonly_connection_preserves_uri_punctuation_in_filename(tmp_path):
    import sqlite3
    from lynchpin.sources.machine_sqlite import connect_readonly
    actual = tmp_path / "capture?detail#part.sqlite"
    decoy = tmp_path / "capture"
    for path, value in [(actual, 2), (decoy, 1)]:
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE evidence (value INTEGER)")
            conn.execute("INSERT INTO evidence VALUES (?)", [value])
    with connect_readonly(actual) as conn:
        assert conn.execute("SELECT value FROM evidence").fetchone() == (2,)
        try:
            conn.execute("DELETE FROM evidence")
        except sqlite3.OperationalError as exc:
            assert "readonly" in str(exc)
        else:
            raise AssertionError("readonly source permitted mutation")


def test_latest_timestamp_seeks_each_nonnullable_index_prefix(tmp_path):
    import sqlite3
    from lynchpin.sources.machine_sqlite import latest_observed_at
    with sqlite3.connect(tmp_path / "fixture.sqlite") as conn:
        conn.execute("CREATE TABLE sample (host TEXT NOT NULL, observed_at TEXT NOT NULL)")
        conn.execute("CREATE INDEX host_time ON sample(host, observed_at)")
        conn.executemany("INSERT INTO sample VALUES (?,?)", [("a","2026-01-01T00:00:00Z"),("b","2026-01-03T00:00:00Z"),("a","2026-01-02T00:00:00Z")])
        statements = []
        conn.set_trace_callback(statements.append)
        assert latest_observed_at(conn,"sample") == "2026-01-03T00:00:00Z"
        sql = next(statement for statement in statements if statement.startswith("WITH RECURSIVE"))
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
        assert any("SEARCH sample" in row and "host=?" in row for row in plan)
        assert not any("SCAN sample" in row for row in plan)


def test_latest_timestamp_keeps_nullable_prefix_records(tmp_path):
    import sqlite3
    from lynchpin.sources.machine_sqlite import latest_observed_at
    with sqlite3.connect(tmp_path / "fixture.sqlite") as conn:
        conn.execute("CREATE TABLE sample (host TEXT, observed_at TEXT NOT NULL)")
        conn.execute("CREATE INDEX host_time ON sample(host, observed_at)")
        conn.executemany("INSERT INTO sample VALUES (?,?)", [("a","2026-01-01T00:00:00Z"),(None,"2026-01-03T00:00:00Z")])
        assert latest_observed_at(conn,"sample") == "2026-01-03T00:00:00Z"


@pytest.mark.parametrize('reader, table, columns, defaults', [
    (machine.service_cgroup_io_samples, 'service_cgroup_io_sample',
     schema.EXPECTED_SERVICE_CGROUP_IO_COLUMNS, 1),
    (machine.service_cgroup_pressure_samples, 'service_cgroup_pressure_sample',
     schema.EXPECTED_SERVICE_CGROUP_PRESSURE_COLUMNS, 1.0),
])
def test_cgroup_windows_seek_units_instead_of_scanning_history(
    monkeypatch, tmp_path, reader, table, columns, defaults
):
    def build(path, *, indexed):
        with sqlite3.connect(path) as conn:
            conn.execute(f"CREATE TABLE {table} ({', '.join(c + (' TEXT NOT NULL' if c == 'unit' else '') for c in columns)})")
            if indexed:
                conn.execute(f'CREATE INDEX {table}_unit_time ON {table}(unit, observed_at)')
            for day in range(1, 29):
                for unit in ('b.service', 'a.service'):
                    named = {'observed_at': f'2026-02-{day:02d}T12:00:00+00:00', 'host': 'host',
                             'boot_id': 'boot', 'unit': unit, 'scope': 'user', 'control_group': f'/{unit}'}
                    conn.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * len(columns))})",
                                 [named.get(c, defaults) for c in columns])
        return path

    plans = []

    def traced(path):
        conn = connect_readonly(path)

        def record(statement):
            if statement.startswith('WITH RECURSIVE') or f'FROM {table}' in statement and 'SELECT' == statement[:6]:
                plans.append(statement)

        conn.set_trace_callback(record)
        return conn

    monkeypatch.setattr(machine, 'connect_readonly', traced)
    window = {'start': date(2026, 2, 10), 'end': date(2026, 2, 11)}
    indexed = build(tmp_path / 'indexed.sqlite', indexed=True)
    rows = list(reader(path=indexed, **window))
    with sqlite3.connect(indexed) as conn:
        plan = [row[3] for row in conn.execute('EXPLAIN QUERY PLAN ' + plans[-1])]
    assert any('unit=? AND observed_at>? AND observed_at<?' in line for line in plan)
    assert not any(line.startswith(f'SCAN {table}') for line in plan)
    assert [(r.observed_at.day, r.unit) for r in rows] == [
        (10, 'a.service'), (10, 'b.service'), (11, 'a.service'), (11, 'b.service')]
    assert rows == list(reader(path=build(tmp_path / 'plain.sqlite', indexed=False), **window))
