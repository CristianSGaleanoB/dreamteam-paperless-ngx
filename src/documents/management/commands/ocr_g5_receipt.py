"""Compatibility command alias for ocr_event_receipt; it defines no second exchange path."""

from documents.management.commands.ocr_event_receipt import Command

__all__ = ["Command"]
