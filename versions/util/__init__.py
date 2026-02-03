import datetime


def get_utc_now():
    """
    Get current UTC time, respecting Django's USE_TZ setting.
    Returns timezone-aware datetime if USE_TZ=True, naive datetime if USE_TZ=False.
    """
    from django.conf import settings
    
    if getattr(settings, 'USE_TZ', True):
        return datetime.datetime.now(datetime.timezone.utc)
    else:
        return datetime.datetime.now()
