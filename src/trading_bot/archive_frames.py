"""Read archived daily bars in the same trading session that supplied them."""
import pandas as pd

from .sessions import ET


def read_frames(payload):
    frames = {}
    for symbol, raw in payload.items():
        labels = raw["index"]
        stamps = [pd.Timestamp(value) for value in labels]
        if any(pd.isna(stamp) for stamp in stamps):
            raise ValueError(f"{symbol}: missing archived bar timestamp")
        aware = {stamp.tzinfo is not None for stamp in stamps}
        if len(aware) > 1:
            raise ValueError(f"{symbol}: mixed dated and timezone-aware bars")
        offsets = {stamp.utcoffset() for stamp in stamps}
        if len(offsets) <= 1:
            index = pd.DatetimeIndex(stamps)
        else:
            index = pd.to_datetime(stamps, utc=True).tz_convert(ET)
            if any(local.tz_localize(None) != original.tz_localize(None)
                   for local, original in zip(index, stamps)):
                raise ValueError(f"{symbol}: offsets do not match an exchange-local bar history")
        frames[symbol] = pd.DataFrame(raw["data"], columns=raw["columns"], index=index)
    return frames
