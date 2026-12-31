"""Project-local observation records, with baseline and incident changes committed together."""
from contextlib import closing
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from src.models.property_consistency import equal, normalize


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(encoded(value).encode('utf-8')).hexdigest()


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec='milliseconds')


class PropertyHistory:
    def __init__(self, project_id, directory, clock=time.time):
        self.project_id = project_id
        self.path = Path(directory) / 'property_consistency.sqlite3'
        self.clock = clock
        self._ready = False

    def _connect(self, *, write=False):
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        elif not self.path.is_file():
            return None
        if self.path.is_symlink():
            raise OSError('属性记录路径不能为链接')
        db = (sqlite3.connect(self.path, timeout=.25) if write else
              sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.25))
        try:
            if write and not self._ready:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS baselines(
                        project TEXT, run TEXT, dut TEXT, item TEXT, fingerprint TEXT,
                        source TEXT, created TEXT, value TEXT,
                        PRIMARY KEY(project, run, dut, item));
                    CREATE TABLE IF NOT EXISTS observations(
                        id INTEGER PRIMARY KEY, project TEXT, run TEXT, dut TEXT, item TEXT,
                        slot TEXT, state TEXT, attempted INTEGER, payload TEXT,
                        UNIQUE(project, run, dut, item, slot));
                    CREATE INDEX IF NOT EXISTS property_observations_scope
                        ON observations(project, run, dut, item, id);
                    CREATE TABLE IF NOT EXISTS incidents(
                        project TEXT, run TEXT, dut TEXT, item TEXT, incident TEXT,
                        began TEXT, last TEXT, recovered TEXT, confirmed REAL,
                        unknown_since TEXT, last_elapsed REAL, last_state TEXT, alerted INTEGER,
                        PRIMARY KEY(project, run, dut, item, incident));
                    CREATE INDEX IF NOT EXISTS property_open_incident
                        ON incidents(project, run, dut, item) WHERE recovered IS NULL;
                """)
                self._ready = True
        except BaseException:
            db.close()
            raise
        return db

    @staticmethod
    def _baseline(db, key):
        return db.execute('SELECT fingerprint,source,created,value FROM baselines '
                          'WHERE project=? AND run=? AND dut=? AND item=?', key).fetchone()

    @staticmethod
    def _protected(value, item, scope):
        if item['template'] == 'serial_number' or item['value_type'] == 'mac':
            return {'digest': fingerprint([scope, value]), 'display': value}
        return {'value': value, 'display': value}

    @staticmethod
    def _matches(expected, actual, item):
        if 'digest' in expected:
            return expected['digest'] == actual['digest']
        return equal(expected['value'], actual['value'], item)

    def save_capture(self, batch, rows):
        """Commit a whole operator-confirmed, protected capture; never overwrite."""
        if not rows or any(row['state'] != 'BASELINE_CAPTURED' for row in rows):
            raise ValueError('基准采集不完整')
        with closing(self._connect(write=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for row in rows:
                key = (self.project_id, batch, row['dut_id'], row['item_id'])
                db.execute('INSERT INTO baselines VALUES(?,?,?,?,?,?,?,?)', (*key,
                    row['scope'], 'pretest_capture', row['finished_at'], encoded(row['protected'])))
                payload = {k: v for k, v in row.items() if k not in ('protected', 'scope')}
                payload.update(project_id=self.project_id, run_id=batch, slot='pretest_capture',
                    baseline_source='pretest_capture', baseline_version=row['scope'],
                    baseline_at=row['finished_at'], expected=row['actual'], comparison_attempted=False,
                    acquisition='property_query', failed_property=False)
                db.execute('INSERT INTO observations(project,run,dut,item,slot,state,attempted,payload) VALUES(?,?,?,?,?,?,?,?)',
                    (*key, 'pretest_capture', 'BASELINE_CAPTURED', 0, encoded(payload)))

    def clear_for_new_pretest_capture(self):
        """Clear visible history and obsolete pre-test capture batches for this project."""
        with closing(self._connect(write=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM observations WHERE project=?', (self.project_id,))
            db.execute('DELETE FROM incidents WHERE project=?', (self.project_id,))
            db.execute("DELETE FROM baselines WHERE project=? AND source='pretest_capture'", (self.project_id,))

    def capture_matches(self, batch, target, item, scope):
        return self.validated_capture(batch, target, item, scope) is not None

    def validated_capture(self, batch, target, item, scope):
        """Return the display value and time of a usable saved capture."""
        capture = self.protected_capture(batch, target, item, scope)
        return (capture[0]['display'], capture[1]) if capture is not None else None

    def protected_capture(self, batch, target, item, scope):
        """Read an operator-confirmed baseline without creating a run record."""
        if not batch:
            return None
        db = self._connect()
        if db is None:
            return None
        with closing(db):
            key = (self.project_id, batch, target['dut_id'], item['id'])
            row = self._baseline(db, key)
            if not row or row[0] != scope or row[1] != 'pretest_capture' or not db.execute(
                    'SELECT 1 FROM observations WHERE project=? AND run=? AND dut=? AND item=? '
                    'AND slot=? AND state=?', (*key, 'pretest_capture', 'BASELINE_CAPTURED')).fetchone():
                return None
            try:
                value = json.loads(row[3])
                if item['template'] == 'serial_number' or item['value_type'] == 'mac':
                    if (isinstance(value['display'], str) and isinstance(value['digest'], str)
                            and len(value['digest']) == 64 and all(c in '0123456789abcdef' for c in value['digest'])):
                        return value, row[2]
                elif normalize(value['value'], item) == value['value']:
                    return dict(value, display=value['value']), row[2]
            except (KeyError, TypeError, ValueError):
                return None
        return None

    @classmethod
    def compare_capture(cls, expected, raw, item, scope):
        return cls._matches(expected, cls._protected(normalize(raw, item), item, scope), item)

    def record(self, run, target, item, slot, cycle, scope, trigger, elapsed, duration,
               *, raw=None, reference=None, state=None, reason='', attempted=False, reused=False):
        key = (self.project_id, run, target['dut_id'], item['id'])
        when = timestamp(self.clock())
        with closing(self._connect(write=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT id FROM observations WHERE project=? AND run=? AND dut=? AND item=? AND slot=?',
                          (*key, slot)).fetchone():
                return None
            baseline = self._baseline(db, key)
            is_first_capture = baseline is None and item['baseline_source'] == 'first_valid' and not item['history_run']
            actual = None
            if state is None:
                try:
                    actual = self._protected(normalize(raw, item), item, scope)
                except ValueError:
                    state, reason = 'UNKNOWN', 'invalid_value'
            if baseline is None and state is None:
                baseline, captured, reason = self._freeze(db, key, item, scope, when, actual, reference)
                if not baseline:
                    state = 'PENDING_BASELINE'
                elif captured:
                    state = 'BASELINE_CAPTURED'
            if state is None:
                if baseline[0] != scope:
                    state, reason = 'PENDING_BASELINE', 'baseline_identity_changed'
                else:
                    state = 'PASS' if self._matches(json.loads(baseline[3]), actual, item) else 'MISMATCH'
            action = item['on_mismatch'] if state == 'MISMATCH' else item['on_unknown'] if state == 'UNKNOWN' else 'record'
            row = dict(project_id=self.project_id, run_id=run, dut_id=target['dut_id'], dut=target['label'],
                       item_id=item['id'], label=item['label'], slot=slot, cycle=cycle, trigger_at=timestamp(trigger),
                       finished_at=when, seconds=round(duration, 6), state=state, reason=reason,
                       comparison=item['comparison'], baseline_source=item['baseline_source'],
                       baseline_version=scope, baseline_at=baseline[2] if baseline else None,
                       expected=json.loads(baseline[3])['display'] if baseline else None,
                       actual=actual['display'] if actual else None, failed_property=action == 'fail_property',
                       acquisition='existing_read' if reused else 'property_query' if attempted else 'none',
                       comparison_attempted=bool(attempted and not is_first_capture and state not in (
                           'BASELINE_CAPTURED', 'PENDING_BASELINE', 'SKIPPED', 'CANCELLED')))
            self._incident(db, key, row, elapsed, action)
            db.execute('INSERT INTO observations(project,run,dut,item,slot,state,attempted,payload) VALUES(?,?,?,?,?,?,?,?)',
                       (*key, slot, state, int(row['comparison_attempted']), encoded(row)))
            return row

    def _freeze(self, db, key, item, scope, when, actual, reference):
        source = item['baseline_source']
        historical = item['history_run']
        captured = False
        if historical:
            previous = self._baseline(db, (key[0], historical, *key[2:]))
            if not previous or previous[0] != scope or previous[1] != source:
                return None, False, 'historical_baseline_mismatch'
            value, when = previous[3], previous[2]
        elif source == 'pretest_capture':
            return None, False, 'baseline_missing'
        elif source == 'first_valid':
            value, captured = encoded(actual), True
        else:
            supplied = item['expected'].get(key[2]) if source == 'manual' else reference
            if supplied is None:
                return None, False, 'baseline_missing'
            try:
                value = encoded(self._protected(normalize(supplied, item), item, scope))
            except ValueError:
                return None, False, 'baseline_invalid'
        baseline = scope, source, when, value
        db.execute('INSERT INTO baselines VALUES(?,?,?,?,?,?,?,?)', (*key, *baseline))
        return baseline, captured, ''

    @staticmethod
    def _incident(db, key, row, elapsed, action):
        state, when = row['state'], row['finished_at']
        active = db.execute('SELECT incident,began,confirmed,unknown_since,last_elapsed,last_state,alerted '
                            'FROM incidents WHERE project=? AND run=? AND dut=? AND item=? AND recovered IS NULL',
                            key).fetchone()
        if active is None:
            if state not in ('MISMATCH', 'UNKNOWN'):
                return
            if state == 'UNKNOWN' and action != 'alert':
                return
            incident = fingerprint([*key, row['slot']])[:32]
            db.execute('INSERT INTO incidents VALUES(?,?,?,?,?,?,?,NULL,?,?,?,?,?)',
                       (*key, incident, when, when, 0, when if state == 'UNKNOWN' else None, elapsed, state,
                        int(action == 'alert')))
            row.update(incident_id=incident, incident_started=when, confirmed_seconds=0,
                       alert='opened' if action == 'alert' else '')
            return
        incident, began, confirmed, unknown, previous_elapsed, previous_state, alerted = active
        if state == previous_state == 'MISMATCH' and elapsed >= previous_elapsed:
            confirmed += elapsed - previous_elapsed
        if state in ('UNKNOWN', 'SKIPPED', 'CANCELLED', 'PENDING_BASELINE'):
            unknown = unknown or when
        row.update(incident_id=incident, incident_started=began, confirmed_seconds=round(confirmed, 6),
                   unknown_since=unknown, unknown_until=when if unknown and state in ('PASS', 'MISMATCH') else None,
                   recovered_at=when if state == 'PASS' else None)
        if state == 'PASS' and alerted:
            row['alert'] = 'recovered'
        elif action == 'alert' and not alerted:
            row['alert'] = 'opened'
            alerted = 1
        if state in ('PASS', 'MISMATCH'):
            unknown = None
        db.execute('UPDATE incidents SET last=?,recovered=?,confirmed=?,unknown_since=?,last_elapsed=?,last_state=?,alerted=? '
                   'WHERE project=? AND run=? AND dut=? AND item=? AND incident=?',
                   (when, row['recovered_at'], confirmed, unknown, elapsed, state, alerted, *key, incident))

    def page(self, *, run='', dut='', item='', before=None, limit=100, include_overview=False, checks_only=False):
        """Page matching records and optionally return the project-wide overview."""
        if not 1 <= limit <= 100:
            raise ValueError('记录页大小无效')
        db = self._connect()
        if db is None:
            page = dict(rows=[], counts={}, before=None, attempted=0)
            if include_overview:
                page['overview'] = []
            return page
        with closing(db):
            if include_overview:
                db.execute('BEGIN')
            where, args = 'project=?', [self.project_id]
            if checks_only:
                where += " AND slot<>'pretest_capture'"
            if run:
                where += ' AND run=?'
                args.append(run)
            if dut:
                where += ' AND dut=?'
                args.append(dut)
            if item:
                where += ' AND item=?'
                args.append(item)
            counts = db.execute(f'SELECT state,COUNT(*),SUM(attempted) FROM observations WHERE {where} GROUP BY state',
                                args).fetchall()
            if before is not None:
                where += ' AND id<?'
                args.append(before)
            rows = db.execute(f'SELECT id,payload FROM observations WHERE {where} ORDER BY id DESC LIMIT ?',
                              (*args, limit + 1)).fetchall()
            page = dict(rows=[dict(json.loads(payload), id=identifier) for identifier, payload in rows[:limit]],
                        counts={state: count for state, count, _ in counts},
                        attempted=sum(attempted for _, _, attempted in counts),
                        before=rows[limit - 1][0] if len(rows) > limit else None)
            if include_overview:
                overview = db.execute(
                    "SELECT payload FROM observations WHERE id IN (SELECT MAX(id) FROM observations "
                    "WHERE project=? AND slot<>'pretest_capture' GROUP BY item,dut) "
                    "UNION ALL SELECT payload FROM observations WHERE project=? AND slot='pretest_capture'",
                    (self.project_id, self.project_id))
                page['overview'] = [json.loads(payload) for (payload,) in overview]
            return page

    def export(self, destination):
        path = Path(destination)
        if not path.is_absolute() or path.suffix.lower() != '.csv' or path.is_symlink():
            raise ValueError('请选择有效的 CSV 文件路径')
        temporary = path.with_name('.dutpilot-' + uuid.uuid4().hex + '.tmp')
        fields = ('project_id', 'run_id', 'dut_id', 'dut', 'item_id', 'label', 'cycle', 'slot', 'trigger_at',
                  'finished_at', 'seconds', 'baseline_source', 'baseline_version', 'baseline_at', 'comparison',
                  'expected', 'actual', 'state', 'reason', 'acquisition', 'failed_property', 'incident_id', 'incident_started',
                  'confirmed_seconds', 'unknown_since', 'unknown_until', 'recovered_at')
        count = 0
        db = self._connect()
        try:
            with temporary.open('x', encoding='utf-8-sig', newline='') as stream:
                writer = csv.writer(stream)
                writer.writerow(fields)
                if db is not None:
                    rows = db.execute('SELECT payload FROM observations WHERE project=? ORDER BY id', (self.project_id,))
                    for (payload,) in rows:
                        row = json.loads(payload)
                        cells = []
                        for field in fields:
                            value = row.get(field)
                            if isinstance(value, dict):
                                value = encoded(value)
                            if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
                                value = "'" + value
                            cells.append(value)
                        writer.writerow(cells)
                        count += 1
            os.replace(temporary, path)
        finally:
            if db is not None:
                db.close()
            temporary.unlink(missing_ok=True)
        return count
