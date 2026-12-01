"""Optional SQLite accelerator for the original-line index.

The ordinary line table is authoritative on every supported SQLite build.
A database moved between machines is reconciled by the usual migrate step.
"""
from django.db import OperationalError, connections, transaction


def supports_trigrams(cursor):
    # Probing the tokenizer also works for SQLite builds with a dynamically
    # loaded FTS5 module; a compile option or version alone is insufficient.
    try:
        cursor.execute("""
            CREATE VIRTUAL TABLE temp.kb_trigram_probe USING fts5(
                value, tokenize='trigram case_sensitive 1', detail=none)
        """)
    except OperationalError as exc:
        if any(reason in str(exc).lower() for reason in ("no such module", "tokenizer", "unrecognized option")):
            return False
        raise
    cursor.execute("DROP TABLE temp.kb_trigram_probe")
    return True


def configure_trigrams(sender, using, **kwargs):
    connection = connections[using]
    with connection.cursor() as cursor:
        cursor.execute("""SELECT name FROM sqlite_master WHERE name IN
            ('kb_documentsearchline', 'kb_search_insert', 'kb_search_delete', 'kb_search_trigrams')""")
        present = {name for (name,) in cursor.fetchall()}
        if "kb_documentsearchline" not in present:
            return
        available = supports_trigrams(cursor)
        triggers = {"kb_search_insert", "kb_search_delete"}
        if available and triggers.issubset(present) and "kb_search_trigrams" in present:
            return
        if not available and not (triggers & present):
            return
        with transaction.atomic(using=using):
            for trigger in triggers:
                cursor.execute("DROP TRIGGER IF EXISTS " + trigger)
            if not available:
                # An FTS-less engine cannot drop the virtual table itself. It
                # stays dormant and is rebuilt if the DB moves back to FTS5.
                return
            cursor.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS kb_search_trigrams USING fts5(
                    folded, content='kb_documentsearchline', content_rowid='id',
                    tokenize='trigram case_sensitive 1', detail=none)
            """)
            cursor.execute("INSERT INTO kb_search_trigrams(kb_search_trigrams) VALUES ('rebuild')")
            cursor.execute("""
                CREATE TRIGGER kb_search_insert AFTER INSERT ON kb_documentsearchline BEGIN
                    INSERT INTO kb_search_trigrams(rowid,folded) VALUES (NEW.id,NEW.folded);
                END
            """)
            cursor.execute("""
                CREATE TRIGGER kb_search_delete AFTER DELETE ON kb_documentsearchline BEGIN
                    INSERT INTO kb_search_trigrams(kb_search_trigrams,rowid,folded)
                    VALUES ('delete',OLD.id,OLD.folded);
                END
            """)
