from versions.models import Versionable

from django.db import connection, connections
from django.apps import apps


def database_connection(dbname=None):
    if dbname:
        return connections[dbname]
    else:
        return connection


def get_app_models(app_name, include_auto_created=False):
    return apps.get_app_config(app_name).get_models(
        include_auto_created=include_auto_created)


def versionable_models(app_name, include_auto_created=False):
    return [m for m in get_app_models(app_name, include_auto_created) if
            issubclass(m, Versionable)]
