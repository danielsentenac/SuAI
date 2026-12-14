"""RGA conventions (confirmed by D. Sentenac, 2026-12-11).

An RGA is identified by its channel prefix, e.g. "VAC_TOWERBS_RGAGd4".
Mass channels are "<prefix>_<MMM>" (3-digit mass). Readings may legitimately be negative.

Running state:
  RGAs with a "<prefix>_RUNNING" channel:  1 = running, anything else = not running
  RGAs with a "<prefix>_Control" channel:  2 = running, 0 or 1 = not running
"""
import math

AIR_MASSES = (28, 32)          # leak signature; 14 and 40 as confirmation
SELECTED_MASSES = (2, 4, 12, 14, 16, 17, 18, 20, 28, 32, 40, 44)


def mass_channel(prefix, mass):
    return "%s_%03d" % (prefix, mass)


def running_channel(prefix, available):
    """Name of the channel that tells whether this RGA is running, or None."""
    for suffix in ("_RUNNING", "_Control"):
        if prefix + suffix in available:
            return prefix + suffix
    return None


def is_running(channel, value):
    """True / False, or None when the value is not a number."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    if channel.endswith("_RUNNING"):
        return value == 1
    if channel.endswith("_Control"):
        return value == 2
    raise ValueError("not a running-state channel: " + channel)
