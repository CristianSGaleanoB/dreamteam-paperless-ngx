from django.db.backends.postgresql import compiler
from django.db.backends.postgresql.compiler import SQLAggregateCompiler
from django.db.backends.postgresql.compiler import SQLCompiler

from documents.search_projection.postgresql.writes import CaptureWrite

__all__ = [
    "SQLAggregateCompiler",
    "SQLCompiler",
    "SQLDeleteCompiler",
    "SQLInsertCompiler",
    "SQLUpdateCompiler",
]


class SQLInsertCompiler(CaptureWrite, compiler.SQLInsertCompiler):
    pass


class SQLUpdateCompiler(CaptureWrite, compiler.SQLUpdateCompiler):
    pass


class SQLDeleteCompiler(CaptureWrite, compiler.SQLDeleteCompiler):
    pass
