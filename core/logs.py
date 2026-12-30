"""Logging helpers."""
import logging
import sys

import discord


def log_ignored(log: logging.Logger, context: str):
    """
    Record an exception that the caller deliberately survives (call it inside an `except` block).
    Deleted messages/channels and missing permissions are routine on Discord, so they stay at DEBUG level.
    """
    routine = isinstance(sys.exc_info()[1], (discord.NotFound, discord.Forbidden))
    log.log(logging.DEBUG if routine else logging.WARNING, "Ignored error in %s", context, exc_info=True)
