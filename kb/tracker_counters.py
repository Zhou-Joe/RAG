"""Counters that the database itself raises on every write to the data behind a tracker question.

A check that saw the same counters saw the same data and need not read the rows again.
Rows are written in many ways here (save, update, bulk_create, bulk_update); a trigger sees all of them,
while the update time of a row is not raised by all of them.
"""
import threading

from django.db import transaction

TABLE = 'kb_trackerchange'
MARK = 'triggers'  # Which wording of the triggers is in the database; raised by nothing.
VERSION = 1
RAISE = 'ON CONFLICT (name) DO UPDATE SET version = version + 1;'
RAISE_ALL = f"UPDATE {TABLE} SET version = version + 1 WHERE name <> '{MARK}';"
MARKED = f"INSERT INTO {TABLE} (name, version) VALUES ('{MARK}', {VERSION}) ON CONFLICT (name) DO UPDATE SET version = {VERSION};"
_LOCK = threading.Lock()
STATE = {'ready': False, 'repaired': 0, 'failed': ''}


def _one(value):
    return f'INSERT INTO {TABLE} (name, version) VALUES ({value}, 1) {RAISE}'


def _start(value):
    return f'INSERT OR IGNORE INTO {TABLE} (name, version) VALUES ({value}, 1);'


def _when(value, condition):
    return f'INSERT INTO {TABLE} (name, version) SELECT {value}, 1 WHERE {condition} {RAISE}'


def _found(value, rows):
    return f'INSERT INTO {TABLE} (name, version) SELECT DISTINCT {value}, 1 FROM {rows} {RAISE}'


def _trigger(name, event, statements):
    return name, f'CREATE TRIGGER IF NOT EXISTS {name} {event} BEGIN {" ".join(statements)} END;'


def _below(library):
    """A library and every library below it. The top one decides for all of them."""
    return (f'(WITH RECURSIVE under(id) AS (SELECT {library} UNION SELECT k.id FROM kb_knowledgebase k '
            'JOIN under u ON k.parent_id = u.id) SELECT id FROM under)')


def _library_sheets(library):
    """Tables designed from documents read every document of their library and of the libraries below it."""
    return _found("'s' || sh.id", 'kb_trackersheet sh JOIN kb_kbtracker t ON t.id = sh.tracker_id WHERE t.kb_id IN '
                 + _below(library) + ' OR t.kb_id = (SELECT parent_id FROM kb_knowledgebase WHERE id = ' + library + ')')


DOCUMENT_CHANGED = ('WHEN NEW.original_name IS NOT OLD.original_name OR NEW.status IS NOT OLD.status '
                    'OR NEW.tracker_item_id IS NOT OLD.tracker_item_id OR NEW.kb_id IS NOT OLD.kb_id')
LIBRARY_CHANGED = ('WHEN NEW.slug IS NOT OLD.slug OR NEW.parent_id IS NOT OLD.parent_id '
                   'OR NEW.visibility IS NOT OLD.visibility OR NEW.department IS NOT OLD.department '
                   'OR NEW.created_by_id IS NOT OLD.created_by_id OR NEW.category IS NOT OLD.category '
                   'OR NEW.table_query IS NOT OLD.table_query OR NEW.active_fields IS NOT OLD.active_fields '
                   'OR NEW.is_folder IS NOT OLD.is_folder')

TRIGGERS = [
    _trigger('tracker_change_row_insert', 'AFTER INSERT ON kb_trackerrow', [_one("'t' || NEW.tracker_id")]),
    _trigger('tracker_change_row_update', 'AFTER UPDATE ON kb_trackerrow',
             [_one("'t' || NEW.tracker_id"), _when("'t' || OLD.tracker_id", 'OLD.tracker_id IS NOT NEW.tracker_id')]),
    _trigger('tracker_change_row_delete', 'AFTER DELETE ON kb_trackerrow', [_one("'t' || OLD.tracker_id")]),
    # A new table changes a question about its folder, before it has a single row.
    _trigger('tracker_change_tracker_insert', 'AFTER INSERT ON kb_kbtracker', [_start("'t' || NEW.id")]),
    _trigger('tracker_change_tracker_update',
             'AFTER UPDATE ON kb_kbtracker WHEN NEW.fields IS NOT OLD.fields OR NEW.enabled IS NOT OLD.enabled '
             'OR NEW.kb_id IS NOT OLD.kb_id', [_one("'t' || NEW.id")]),
    # The title of a row is the name of its set of materials.
    _trigger('tracker_change_item_update', 'AFTER UPDATE ON kb_trackeritem',
             [_one("'t' || NEW.tracker_id"), _when("'t' || OLD.tracker_id", 'OLD.tracker_id IS NOT NEW.tracker_id')]),
    _trigger('tracker_change_item_delete', 'AFTER DELETE ON kb_trackeritem', [_one("'t' || OLD.tracker_id")]),
    # A document is the source of a row's own title, a member of a row's set of materials, or a source file of a designed table.
    _trigger('tracker_change_document_insert', 'AFTER INSERT ON kb_document', [
        _found("'t' || tracker_id", 'kb_trackeritem WHERE id = NEW.tracker_item_id'), _library_sheets('NEW.kb_id')]),
    _trigger('tracker_change_document_update', f'AFTER UPDATE ON kb_document {DOCUMENT_CHANGED}', [
        _found("'t' || tracker_id", 'kb_trackerrow WHERE document_id = NEW.id'),
        _found("'t' || tracker_id", 'kb_trackerrow WHERE item_id = NEW.tracker_item_id OR item_id = OLD.tracker_item_id'),
        _found("'t' || tracker_id", 'kb_trackeritem WHERE id = NEW.tracker_item_id OR id = OLD.tracker_item_id'),
        _found("'s' || sheet_id", 'kb_trackersheetsource WHERE document_id = NEW.id'), _library_sheets('NEW.kb_id')]),
    _trigger('tracker_change_document_delete', 'AFTER DELETE ON kb_document', [
        _found("'t' || tracker_id", 'kb_trackerrow WHERE document_id = OLD.id'),
        _found("'t' || tracker_id", 'kb_trackerrow WHERE item_id = OLD.tracker_item_id'),
        _found("'t' || tracker_id", 'kb_trackeritem WHERE id = OLD.tracker_item_id'),
        _found("'s' || sheet_id", 'kb_trackersheetsource WHERE document_id = OLD.id'), _library_sheets('OLD.kb_id')]),
    # Who may read a library leaves out the rows whose materials lie in it, in tables that are not in that library.
    # So any change to a library's access, to the departments it is shared with or to a department's name is read
    # again by every table. Only columns nothing is read from (counts, descriptions, the update time) are left out.
    _trigger('tracker_change_library_insert', 'AFTER INSERT ON kb_knowledgebase WHEN NEW.parent_id IS NOT NULL', [RAISE_ALL]),
    _trigger('tracker_change_library_update', f'AFTER UPDATE ON kb_knowledgebase {LIBRARY_CHANGED}', [RAISE_ALL]),
    _trigger('tracker_change_grant_insert', 'AFTER INSERT ON kb_knowledgebase_shared_departments', [RAISE_ALL]),
    _trigger('tracker_change_grant_update', 'AFTER UPDATE ON kb_knowledgebase_shared_departments', [RAISE_ALL]),
    _trigger('tracker_change_grant_delete', 'AFTER DELETE ON kb_knowledgebase_shared_departments', [RAISE_ALL]),
    _trigger('tracker_change_department', 'AFTER UPDATE OF name ON accounts_department', [RAISE_ALL]),
    _trigger('tracker_change_sheet_insert', 'AFTER INSERT ON kb_trackersheet', [_one("'s' || NEW.id")]),
    _trigger('tracker_change_sheet_update', 'AFTER UPDATE ON kb_trackersheet', [_one("'s' || NEW.id")]),
    _trigger('tracker_change_sheet_delete', 'AFTER DELETE ON kb_trackersheet', [_one("'s' || OLD.id")]),
    _trigger('tracker_change_source_insert', 'AFTER INSERT ON kb_trackersheetsource', [_one("'s' || NEW.sheet_id")]),
    _trigger('tracker_change_source_update', 'AFTER UPDATE ON kb_trackersheetsource',
             [_one("'s' || NEW.sheet_id"), _when("'s' || OLD.sheet_id", 'OLD.sheet_id IS NOT NEW.sheet_id')]),
    _trigger('tracker_change_source_delete', 'AFTER DELETE ON kb_trackersheetsource', [_one("'s' || OLD.sheet_id")]),
    _trigger('tracker_change_entry_insert', 'AFTER INSERT ON kb_trackersheetentry',
             [_found("'s' || sheet_id", 'kb_trackersheetsource WHERE id = NEW.source_id')]),
    _trigger('tracker_change_entry_update', 'AFTER UPDATE ON kb_trackersheetentry',
             [_found("'s' || sheet_id", 'kb_trackersheetsource WHERE id = NEW.source_id'),
              _found("'s' || sheet_id", 'kb_trackersheetsource WHERE id = OLD.source_id')]),
    _trigger('tracker_change_entry_delete', 'AFTER DELETE ON kb_trackersheetentry',
             [_found("'s' || sheet_id", 'kb_trackersheetsource WHERE id = OLD.source_id')]),
]
NAMES = tuple(name for name, _ in TRIGGERS)


def ensure():
    """Look for the triggers once per process, before a first answer is kept; tell whether the counters can be trusted.

    A migration that rebuilds a table drops its triggers without a word, and a later wording of a trigger
    replaces an older one under the same name. Whatever was checked before a repair is checked again:
    every counter is raised.
    """
    if STATE['ready'] or STATE['failed']:
        return STATE['ready']
    from django.db import connection
    if connection.in_atomic_block:
        return False  # putting triggers in place writes to the database: not inside somebody's transaction
    with _LOCK:
        if not STATE['ready'] and not STATE['failed']:
            from django.db import DatabaseError
            try:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT name FROM sqlite_master WHERE type = %s', ['trigger'])
                    present = {row[0] for row in cursor.fetchall()}
                    cursor.execute(f'SELECT version FROM {TABLE} WHERE name = %s', [MARK])
                    found = cursor.fetchone()
                # Without the mark nothing tells which wording is in the database, so all of them go in.
                old = found is None or found[0] != VERSION
                missing = [sql for name, sql in TRIGGERS if old or name not in present]
                if old or missing:
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            for name, _ in TRIGGERS:
                                if old:
                                    cursor.execute(f'DROP TRIGGER IF EXISTS {name}')
                            for sql in missing:
                                cursor.execute(sql)
                            cursor.execute(MARKED)
                            cursor.execute(RAISE_ALL)
                STATE['repaired'] += bool(old or missing)
                STATE['ready'] = True
            except DatabaseError as exc:  # the counters' table is not there: no answer is kept
                STATE['failed'] = type(exc).__name__
    return STATE['ready']


def names_for(tables, sheet=None):
    return [f't{table.pk}' for table in tables] + ([f's{sheet.pk}'] if sheet is not None else [])


def versions(names):
    """The counter of each of these tables. A table never written since the counters began has none, like every other at the start."""
    from .models import TrackerChange
    return tuple(sorted(TrackerChange.objects.filter(name__in=names).values_list('name', 'version')))


def committed(names):
    """The same counters through a connection opened for the moment: only what was committed.

    A transaction that wrote nothing the counters watch reads the same numbers on its own connection.
    Nothing is told for a database that is not a file.
    """
    import sqlite3
    from django.db import connection
    name = str(connection.settings_dict.get('NAME') or '')
    if not name or name == ':memory:':
        return None
    names = list(names)
    try:
        conn = sqlite3.connect(name, timeout=2, uri=name.startswith('file:'))
        try:
            marks = ', '.join('?' * len(names))
            return tuple(sorted(tuple(row) for row in conn.execute(
                f'SELECT name, version FROM {TABLE} WHERE name IN ({marks})', names)))
        finally:
            conn.close()
    except sqlite3.Error:
        return None
