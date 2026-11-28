"""Opt-in PostgreSQL backend: flush captured roots immediately before real commit."""

from django.db.backends.postgresql.base import DatabaseWrapper as PostgreSQLWrapper
from django.db.backends.postgresql.operations import DatabaseOperations

from documents.search_projection.postgresql.transactions import CaptureTransactions


class ProjectionOperations(DatabaseOperations):
    compiler_module = "documents.search_projection.postgresql.compiler"


class DatabaseWrapper(CaptureTransactions, PostgreSQLWrapper):
    ops_class = ProjectionOperations
