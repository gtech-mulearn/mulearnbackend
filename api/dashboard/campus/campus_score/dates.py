"""Date filters of the campus score lists. Timestamps are stored in UTC, but a
date in a filter means the IST calendar day, as in the rest of campus score."""
import datetime

import pytz

IST = pytz.timezone("Asia/Kolkata")


def _start_of_day(day):
    return IST.localize(datetime.datetime.combine(day, datetime.time.min)).astimezone(pytz.utc)


def filter_ist_dates(queryset, field, params):
    """Apply date_from / date_to (both inclusive) to a datetime field. Returns
    (queryset, error message or None)."""
    for key, lookup, extra_days in (("date_from", "gte", 0), ("date_to", "lt", 1)):
        if not params.get(key):
            continue
        try:
            day = datetime.date.fromisoformat(params[key])
            moment = _start_of_day(day + datetime.timedelta(days=extra_days))
        except (ValueError, OverflowError):
            return queryset, f"{key} must be YYYY-MM-DD."
        queryset = queryset.filter(**{f"{field}__{lookup}": moment})
    return queryset, None
