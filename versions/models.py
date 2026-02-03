# Copyright 2014 Swisscom, Sophia Engineering
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import copy
import datetime
import uuid
from collections import namedtuple

from django.db.models.lookups import Lookup
from django.core.exceptions import SuspiciousOperation, ObjectDoesNotExist, FieldDoesNotExist
from django.db import models, router, transaction
from django.db.models import Q, manager
from django.db.models.constants import LOOKUP_SEP
from django.db.models.fields.related import ForeignKey
from django.db.models.query import QuerySet, ModelIterable
from django.db.models.sql.datastructures import Join
from django.db.models.sql.query import Query
from django.db.models.sql.where import AND, WhereNode

from versions.exceptions import DeletionOfNonCurrentVersionError
from versions.settings import get_versioned_delete_collector_class, \
    settings as versions_settings
from versions.util import get_utc_now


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

def validate_uuid(uuid_obj):
    """
    Check that the UUID object is in fact a valid version 4 uuid.
    """
    return isinstance(uuid_obj, uuid.UUID) and uuid_obj.version == 1


QueryTime = namedtuple('QueryTime', 'time active')


class ForeignKeyRequiresValueError(ValueError):
    pass


class VersionedWhereNode(WhereNode):
    def as_sql(self, qn, connection):
        """
        This method identifies joined table aliases in order for
        VersionedExtraWhere.as_sql() to be able to add time restrictions for
        those tables based on the VersionedQuery's querytime value.

        :param qn: In Django 1.7 & 1.8 this is a compiler
        :param connection: A DB connection
        :return: A tuple consisting of (sql_string, result_params)
        """
        # self.children is an array of VersionedExtraWhere-objects
        # from versions.fields import VersionedExtraWhere
        # for child in self.children:
        #     if isinstance(child, VersionedExtraWhere) and not child.params:
        #         _query = qn.query
        #         query_time = _query.querytime.time
        #         apply_query_time = _query.querytime.active
        #         alias_map = _query.alias_map
        #         self._set_child_joined_alias(child, alias_map)
        #         if apply_query_time:
        #             # Add query parameters that have not been added till now
        #             child.set_as_of(query_time)
        #         else:
        #             # Remove the restriction if it's not required
        #             child.sqls = []
        return super(VersionedWhereNode, self).as_sql(qn, connection)

    @staticmethod
    def _set_child_joined_alias(child, alias_map):
        """
        Set the joined alias on the child, for Django >= 1.8.0
        :param child:
        :param alias_map:
        """
        for table in alias_map:
            join = alias_map[table]
            if not isinstance(join, Join):
                continue
            lhs = join.parent_alias
            if (lhs == child.alias and table == child.related_alias) \
                    or (lhs == child.related_alias and table == child.alias):
                child.set_joined_alias(table)
                break


class VersionedQuery(Query):
    """
    VersionedQuery has awareness of the query time restrictions.  When the
    query is compiled, this query time information is passed along to the
    foreign keys involved in the query, so that they can provide that
    information when building the sql.
    """

    def __init__(self, *args, **kwargs):
        from .fields import VersionedWhereNode
        super(VersionedQuery, self).__init__(*args, **kwargs)
        self.where = VersionedWhereNode()
        self.querytime = QueryTime(time=None, active=False)

    def clone(self, *args, **kwargs):
        _clone = super(VersionedQuery, self).clone(*args, **kwargs)
        try:
            _clone.querytime = self.querytime
        except AttributeError:
            # If the caller is using clone to create a different type of Query,
            # that's OK.
            # An example of this is when creating or updating an object, this
            # method is called with a first parameter of sql.UpdateQuery.
            pass
        return _clone

    def get_compiler(self, *args, **kwargs):
        """
        FIXED: Disabled the querytime addition
        Add the query time restriction limit at the last moment.  Applying it
        earlier (e.g. by adding a filter to the queryset) does not allow the
        caching of related object to work (they are attached to a queryset;
        filter() returns a new queryset).
        """
        # if self.querytime.active and \
        #         (not hasattr(self, '_querytime_filter_added') or
        #             not self._querytime_filter_added):
        #     time = self.querytime.time
        #     if time is None:
        #         self.add_q(Q(version_end_date__isnull=True))
        #     else:
        #         self.add_q(
        #             (Q(version_end_date__gt=time) |
        #              Q(version_end_date__isnull=True)) &
        #             Q(version_start_date__lte=time)
        #         )
        #     # Ensure applying these filters happens only a single time (even
        #     # if it doesn't falsify the query, it's just not very comfortable
        #     # to read)
        #     self._querytime_filter_added = True
        return super(VersionedQuery, self).get_compiler(*args, **kwargs)

    def build_filter(self, filter_expr, **kwargs):
        """
        When a query is filtered with an expression like
        .filter(team=some_team_object), where team is a VersionedForeignKey
        field, and some_team_object is a Versionable object, adapt the filter
        value to be (team__identity=some_team_object.identity).

        When the query is built, this will enforce that the tables are joined
        and that the identity column and the as_of restriction is used for
        matching.

        For example, the generated SQL will be like:

           SELECT ... FROM foo INNER JOIN team ON (
                foo.team_id == team.identity
                AND foo.version_start_date <= [as_of]
                AND (foo.version_end_date > [as_of]
                    OR foo.version_end_date IS NULL)) ...

        This is not necessary, and won't be applied, if any of these are true:
        - no as_of is in effect
        - the current objects are being queried
            (e.g. foo.objects.current.filter(...))
        - a terminal object is being used as the lookup value
            (e.g. .filter(team=the_deleted_team_version)
        - the lookup value is not a Versionable
            (e.g. .filter(foo='bar') or .filter(team=non_versionable_team)

        Note that this has the effect that
        Foo.objects.as_of(t1).filter(team=team_object_at_t3) will return the
        Foo objects at t1, and that accessing their team field (e.g. foo.team)
        will return the team object that was associated with them at t1,
        which may be a different object than team_object_at_t3.

        The goal is to make expressions like
        Foo.objects.as_of(tx).filter(team=some_team_object) work as closely
        as possible to standard, non-versioned Django querysets like
        Foo.objects.filter(team=some_team_object).

        :param filter_expr:
        :param kwargs:
        :return: tuple
        """
        updated_kwargs = copy.deepcopy(kwargs)
        updated_kwargs['used_aliases'] = kwargs['can_reuse']
        updated_kwargs.pop('can_reuse', None)
        if isinstance(filter_expr, Q):
            return self._add_q(
                filter_expr,
                **updated_kwargs
            )
        if hasattr(filter_expr, "resolve_expression"):
            if not getattr(filter_expr, "conditional", False):
                raise TypeError("Cannot filter against a non-conditional expression.")
            condition = filter_expr.resolve_expression(
                self, allow_joins=kwargs.get('allow_joins'), reuse=kwargs.get('reuse'), summarize=kwargs.get('summarize')
            )
            if not isinstance(condition, Lookup):
                condition = self.build_lookup(["exact"], condition, True)
            return WhereNode([condition], connector=AND), []
        lookup, value = filter_expr
        if self.querytime.active \
                and isinstance(value, Versionable) and not value.is_latest:
            new_lookup = \
                lookup + LOOKUP_SEP + Versionable.OBJECT_IDENTIFIER_FIELD
            filter_expr = (new_lookup, value.identity)
        return super(VersionedQuery, self).build_filter(filter_expr, **kwargs)

    def add_immediate_loading(self, field_names):
        # TODO: Decide, whether we always want versionable fields to be loaded,
        # even if ``only`` is used and they would be deferred
        # field_names += tuple(Versionable.VERSIONABLE_FIELDS)
        super(VersionedQuery, self).add_immediate_loading(field_names)


class VersionedQuerySet(QuerySet):
    """
    The VersionedQuerySet makes sure that every objects retrieved from it has
    the added property 'query_time' added to it.
    For that matter it override the __getitem__, _fetch_all and _clone methods
    for its parent class (QuerySet).
    """

    def __init__(self, model=None, query=None, *args, **kwargs):
        """
        Overridden so that a VersionedQuery will be used.
        """
        if not query:
            query = VersionedQuery(model)
        super(VersionedQuerySet, self).__init__(model=model, query=query,
                                                *args, **kwargs)
        self.querytime = QueryTime(time=None, active=False)

    @property
    def querytime(self):
        return self._querytime

    @querytime.setter
    def querytime(self, value):
        """
        Sets self._querytime as well as self.query.querytime.
        :param value: None or datetime
        :return:
        """
        self._querytime = value
        self.query.querytime = value
    #
    # def __getitem__(self, k):
    #     """
    #     Overrides the QuerySet.__getitem__ magic method for retrieving a
    #     list-item out of a query set.
    #
    #     :param k: Retrieve the k-th element or a range of elements
    #     :return: Either one element or a list of elements
    #     """
    #     item = super(VersionedQuerySet, self).__getitem__(k)
    #     if isinstance(item, (list,)):
    #         for i in item:
    #             self._set_item_querytime(i)
    #     else:
    #         self._set_item_querytime(item)
    #     return item

    # def _fetch_all(self):
    #     """
    #     Completely overrides the QuerySet._fetch_all method by adding the
    #     timestamp to all objects
    #
    #     :return: See django.db.models.query.QuerySet._fetch_all for return
    #         values
    #     """
    #     if self._result_cache is None:
    #         self._result_cache = list(self.iterator())
    #         # TODO: Do we have to test for ValuesListIterable, ValuesIterable,
    #         # and FlatValuesListIterable here?
    #         if self._iterable_class == ModelIterable:
    #             for x in self._result_cache:
    #                 self._set_item_querytime(x)
    #     if self._prefetch_related_lookups and not self._prefetch_done:
    #         self._prefetch_related_objects()

    def _clone(self, *args, **kwargs):
        """
        Overrides the QuerySet._clone method by adding the cloning of the
        VersionedQuerySet's query_time parameter

        :param kwargs: Same as the original QuerySet._clone params
        :return: Just as QuerySet._clone, this method returns a clone of the
            original object
        """
        clone = super(VersionedQuerySet, self)._clone(**kwargs)
        # clone.querytime = self.querytime
        return clone

    # def _set_item_querytime(self, item, type_check=True):
    #     """
    #     Sets the time for which the query was made on the resulting item
    #
    #     :param item: an item of type Versionable
    #     :param type_check: Check the item to be a Versionable
    #     :return: Returns the item itself with the time set
    #     """
    #     if isinstance(item, Versionable):
    #         item._querytime = self.querytime
    #     elif isinstance(item, VersionedQuerySet):
    #         item.querytime = self.querytime
    #     else:
    #         if type_check:
    #             raise TypeError(
    #                 "This item is not a Versionable, it's a " + str(type(item)))
    #     return item

    def as_of(self, qtime=None):
        """
        Sets the time for which we want to retrieve an object.

        :param qtime: The UTC date and time; if None then use the current
            state (where version_end_date = NULL)
        :return: A VersionedQuerySet
        """
        # New queryset object is created with querytime object
        clone = self._clone()
        clone.querytime = QueryTime(time=qtime, active=False)
        return clone

    def first(self):
        """
        Returns the first object of a query, returns None if no match is found.
        """
        objects = list((self if self.ordered else self.order_by('version_start_date'))[:1])
        if objects:
            return objects[0]
        return None

    def last(self):
        """
        Returns the last object of a query, returns None if no match is found.
        """
        objects = list((self.reverse() if self.ordered else self.order_by('-version_start_date'))[:1])
        if objects:
            return objects[0]
        return None

    @transaction.atomic
    def delete(self, **kwargs):
        """
        Deletes the records in the QuerySet.
        """
        assert self.query.can_filter(), \
            "Cannot use 'limit' or 'offset' with delete."

        # Ensure that only current objects are selected.
        del_query = self.filter(version_end_date__isnull=True)

        # The delete is actually 2 queries - one to find related objects,
        # and one to delete. Make sure that the discovery of related
        # objects is performed on the same database as the deletion.
        del_query._for_write = True

        # Disable non-supported fields.
        del_query.query.select_for_update = False
        del_query.query.select_related = False
        del_query.query.clear_ordering(force=True)

        collector_class = get_versioned_delete_collector_class()
        collector = collector_class(using=del_query.db)
        collector.collect(del_query)
        collector.delete(get_utc_now())

        # Clear the result cache, in case this QuerySet gets reused.
        self._result_cache = None

    delete.alters_data = True
    delete.queryset_only = True


class VersionManager(manager.Manager.from_queryset(VersionedQuerySet)):
    """
    This is the Manager-class for any class that inherits from Versionable
    """

    def get_queryset(self):
        """
        Returns a VersionedQuerySet capable of handling version time
        restrictions.

        :return: VersionedQuerySet
        """
        qs = super(VersionManager, self).get_queryset().filter(active=True)
        if hasattr(self, 'instance') and hasattr(self.instance, '_querytime'):
            qs.querytime = self.instance._querytime
        return qs

    def _apply_rel_filters(self, queryset):
        """
        Providing this method for related fields to return updated filter
        :param queryset:
        :return:
        """
        if hasattr(self, 'instance') and hasattr(self.instance, '_querytime'):
            queryset.querytime = self.instance._querytime
        return queryset

    def as_of(self, time=None):
        """
        Filters Versionables at a given time
        :param time: The timestamp (including timezone info) at which
        Versionables shall be retrieved
        :return: A QuerySet containing the base for a timestamped query.
        """
        return self.get_queryset().as_of(time)

    def next_version(self, object, relations_as_of='end'):
        """
        Return the next version of the given object.

        In case there is no next object existing, meaning the given
        object is the current version, the function returns this version.

        Note that if object's version_end_date is None, this does not check
        the database to see if there is a newer version (perhaps created by
        some other code), it simply returns the passed object.

        ``relations_as_of`` is used to fix the point in time for the version;
        this affects which related objects are returned when querying for
        object relations. See ``VersionManager.version_as_of`` for details
        on valid ``relations_as_of`` values.

        :param Versionable object: object whose next version will be returned.
        :param mixed relations_as_of: determines point in time used to access
            relations. 'start'|'end'|datetime|None
        :return: Versionable
        """
        if object.version_end_date is None:
            next = object
        else:
            next = self.filter(
                Q(identity=object.identity),
                Q(version_start_date__gte=object.version_end_date)
            ).order_by('version_start_date').first()

            if not next:
                raise ObjectDoesNotExist(
                    "next_version couldn't find a next version of object " +
                    str(object.identity))

        return self.adjust_version_as_of(next, relations_as_of)

    def previous_version(self, object, relations_as_of='end'):
        """
        Return the previous version of the given object.

        In case there is no previous object existing, meaning the given object
        is the first version of the object, then the function returns this
        version.

        ``relations_as_of`` is used to fix the point in time for the version;
        this affects which related objects are returned when querying for
        object relations. See ``VersionManager.version_as_of`` for details on
        valid ``relations_as_of`` values.

        :param Versionable object: object whose previous version will be
            returned.
        :param mixed relations_as_of: determines point in time used to access
            relations. 'start'|'end'|datetime|None
        :return: Versionable
        """
        if object.version_birth_date == object.version_start_date:
            previous = object
        else:
            previous = self.filter(
                Q(identity=object.identity),
                Q(version_end_date__lte=object.version_start_date)
            ).order_by('-version_end_date').first()

            if not previous:
                raise ObjectDoesNotExist(
                    "previous_version couldn't find a previous version of "
                    "object " + str(object.identity))

        return self.adjust_version_as_of(previous, relations_as_of)

    def current_published_version(self, object, relations_as_of=None, check_db=False):

        """
        Return the current published version of the given object.

        The current published version is the one having its version_end_date set
        to NULL and is_draft set to False.
        If there is not such a version then it means the object has been
        'deleted' and so there is no current version available. In this case
        the function returns None.

        Note that if check_db is False and object's version_end_date is None,
        this does not check the database to see if there is a newer version
        (perhaps created by some other code), it simply returns the passed
        object.

        ``relations_as_of`` is used to fix the point in time for the version;
        this affects which related objects are returned when querying for
        object relations. See ``VersionManager.version_as_of`` for details on
        valid ``relations_as_of`` values.

        :param Versionable object: object whose current published version will be
            returned.
        :param mixed relations_as_of: determines point in time used to access
            relations. 'start'|'end'|datetime|None
        :param bool check_db: Whether or not to look in the database for a
            more recent version
        :return: Versionable
        """
        if object.version_end_date is None and not object.is_draft and not check_db:
            current = object
        else:
            current = self.current.filter(is_draft=False, identity=object.identity).first()

        return self.adjust_version_as_of(current, relations_as_of)

    def current_version(self, object, relations_as_of=None, check_db=False):
        """
        Return the current version of the given object.

        The current version is the one having its version_end_date set to NULL.
        If there is not such a version then it means the object has been
        'deleted' and so there is no current version available. In this case
        the function returns None.

        Note that if check_db is False and object's version_end_date is None,
        this does not check the database to see if there is a newer version
        (perhaps created by some other code), it simply returns the passed
        object.

        ``relations_as_of`` is used to fix the point in time for the version;
        this affects which related objects are returned when querying for
        object relations. See ``VersionManager.version_as_of`` for details on
        valid ``relations_as_of`` values.

        :param Versionable object: object whose current version will be
            returned.
        :param mixed relations_as_of: determines point in time used to access
            relations. 'start'|'end'|datetime|None
        :param bool check_db: Whether or not to look in the database for a
            more recent version
        :return: Versionable
        """
        if object.version_end_date is None and not check_db:
            current = object
        else:
            current = self.current.filter(identity=object.identity).first()

        return self.adjust_version_as_of(current, relations_as_of)

    def get_published_version_list(self, object):
        """
        Return the published version list of the given object.

        The published version is the one having its is_draft set to True.

        :param Versionable object: object whose published version list would be
            returned.
        :return: A VersionedQuerySet
        """
        return self.filter(is_draft=False, identity=object.identity).order_by('-version_start_date')

    @staticmethod
    def adjust_version_as_of(version, relations_as_of):
        """
        Adjusts the passed version's as_of time to an appropriate value, and
        returns it.

        ``relations_as_of`` is used to fix the point in time for the version;
        this affects which related objects are returned when querying for
        object relations.
        Valid ``relations_as_of`` values and how this affects the returned
        version's as_of attribute:
        - 'start': version start date
        - 'end': version end date - 1 microsecond (no effect if version is
            current version)
        - datetime object: given datetime (raises ValueError if given datetime
            not valid for version)
        - None: unset (related object queries will not be restricted to a
            point in time)

        :param Versionable object: object whose as_of will be adjusted as
            requested.
        :param mixed relations_as_of: valid values are the strings 'start' or
            'end', or a datetime object.
        :return: Versionable
        """
        if not version:
            return version

        if relations_as_of == 'end':
            if version.is_current:
                # Ensure that version._querytime is active, in case it wasn't
                # before.
                version.as_of = None
            else:
                version.as_of = version.version_end_date - datetime.timedelta(
                    microseconds=1)
        elif relations_as_of == 'start':
            version.as_of = version.version_start_date
        elif isinstance(relations_as_of, datetime.datetime):
            as_of = relations_as_of
            if not as_of >= version.version_start_date:
                raise ValueError(
                    "Provided as_of '{}' is earlier than version's start "
                    "time '{}'".format(
                        as_of.isoformat(),
                        version.version_start_date.isoformat()
                    )
                )
            if version.version_end_date is not None \
                    and as_of >= version.version_end_date:
                raise ValueError(
                    "Provided as_of '{}' is later than version's start "
                    "time '{}'".format(
                        as_of.isoformat(),
                        version.version_end_date.isoformat()
                    )
                )
            version.as_of = as_of
        elif relations_as_of is None:
            version._querytime = QueryTime(time=None, active=False)
        else:
            raise TypeError(
                "as_of parameter must be 'start', 'end', None, or datetime "
                "object")

        return version

    @property
    def current(self):
        return self.as_of(None)

    def create(self, **kwargs):
        """
        Creates an instance of a Versionable
        :param kwargs: arguments used to initialize the class instance
        :return: a Versionable instance of the class
        """
        return self._create_at(None, **kwargs)

    def _create_at(self, timestamp=None, id=None, forced_identity=None,
                   **kwargs):
        """
        WARNING: Only for internal use and testing.

        Create a Versionable having a version_start_date and
        version_birth_date set to some pre-defined timestamp

        :param timestamp: point in time at which the instance has to be created
        :param id: version 4 UUID unicode object.  Usually this is not
            specified, it will be automatically created.
        :param forced_identity: version 4 UUID unicode object.  For internal
            use only.
        :param kwargs: arguments needed for initializing the instance
        :return: an instance of the class
        """
        unique_id = Versionable.uuid(id)
        if forced_identity:
            ident = Versionable.uuid(forced_identity)
        else:
            ident = unique_id

        if timestamp is None:
            timestamp = get_utc_now()
        kwargs['unique_id'] = unique_id
        kwargs['identity'] = ident
        kwargs['version_start_date'] = timestamp
        kwargs['version_birth_date'] = timestamp
        return super(VersionManager, self).create(**kwargs)


class AllObjectsQuerySet():
    """
    Custom queryset for overriding the update/bulk_create method
    """

class AllObjectsManager(manager.Manager):
    """
    Object manager to handle custom queryset for all objects
    """


class Versionable(models.Model):
    """
    This is pretty much the central point for versioning objects.
    """
    UNCHECKED_FIELDS = ['parent']
    VERSION_IDENTIFIER_FIELD = 'unique_id'
    OBJECT_IDENTIFIER_FIELD = 'identity'
    VERSIONABLE_FIELDS = [VERSION_IDENTIFIER_FIELD, OBJECT_IDENTIFIER_FIELD,
                          'version_start_date',
                          'version_end_date', 'version_birth_date', 'is_draft']

    unique_id = models.UUIDField(unique=True, default=uuid.uuid1)
    """id stands for ID and is the primary key; sometimes also referenced
    as the surrogate key"""

    if versions_settings.VERSIONS_USE_UUIDFIELD:
        identity = models.UUIDField()
        """identity is used as the identifier of an object, ignoring its
        versions; sometimes also referenced as the natural key"""
    else:
        identity = models.CharField(max_length=36)
        """identity is used as the identifier of an object, ignoring its
        versions; sometimes also referenced as the natural key"""

    version_start_date = models.DateTimeField()
    """version_start_date points the moment in time, when a version was
    created (ie. an versionable was cloned). This means, it points the start
    of a clone's validity period"""

    version_end_date = models.DateTimeField(null=True, default=None,
                                            blank=True)
    """version_end_date, if set, points the moment in time, when the entry was
    duplicated (ie. the entry was cloned). It points therefore the end of a
    clone's validity period"""

    version_birth_date = models.DateTimeField()
    """version_birth_date contains the timestamp pointing to when the
    versionable has been created (independent of any version); This timestamp
    is bound to an identity"""

    active = models.BooleanField(default=True)

    STATUS_INVALID = 0
    STATUS_DRAFT = 10
    STATUS_PUBLISHED = 20
    STATUS_ARCHIVED = 30
    STATUS_PROCESSING = 40
    STATUS_PENDING_RELEASE = 50
    STATUS_CHOICES = (
            (STATUS_INVALID, 'Invalid'),
            (STATUS_DRAFT, 'Draft'),
            (STATUS_PUBLISHED, 'Published'),
            (STATUS_ARCHIVED, 'Archived'),
            (STATUS_PROCESSING, 'Processing'),
            (STATUS_PENDING_RELEASE, 'Pending Release'),
    )
    CLIENT_WRITE_STATUS_CHOICES = (
        (STATUS_DRAFT, 'Draft'),
        (STATUS_PUBLISHED, 'Published'),
        (STATUS_PENDING_RELEASE, 'Pending Release'),
    )

    status = models.PositiveSmallIntegerField(choices=STATUS_CHOICES, default=STATUS_DRAFT,
                                              help_text="Every versionable instance needs to be in some state")
    # TODO: Remove this after running the migration script from challenges to questionnaires
    created_through_script = models.BooleanField(
        default=False,
        help_text='Temporary field to detect if objects are created through script'
    )
    parent = models.ForeignKey('self', null=True, blank=True, help_text='Link to the parent version', on_delete=models.SET_NULL, to_field='unique_id')
    """
    This field represent current state of this instance.
    Status of an instance can be changed without having a new version.
    For example - Version can move from draft to publish state with same version id.
    """

    objects = VersionManager()
    all_objects = AllObjectsManager()
    """Make the versionable compliant with Django"""

    as_of = None
    """Hold the timestamp at which the object's data was looked up. Its value
    must always be in between the version_start_date and the
    version_end_date"""

    class Meta:
        abstract = True
        unique_together = (('identity', 'unique_id'),)
        base_manager_name = 'all_objects'

    def __init__(self, *args, **kwargs):
        super(Versionable, self).__init__(*args, **kwargs)

        # _querytime is for library-internal use.
        self._querytime = QueryTime(time=None, active=False)

        # Ensure that the versionable field values are set.
        # If there are any deferred fields, then this instance is being
        # initialized from data in the database, and thus these values will
        # already be set (unless the fields are deferred, in which case they
        # should not be set here).
        if not self.get_deferred_fields():
            if not getattr(self, 'version_start_date', None):
                setattr(self, 'version_start_date', get_utc_now())
            if not getattr(self, 'version_birth_date', None):
                setattr(self, 'version_birth_date', self.version_start_date)
            if not getattr(self, self.VERSION_IDENTIFIER_FIELD, None):
                setattr(self, self.VERSION_IDENTIFIER_FIELD, self.uuid())
            if not getattr(self, self.OBJECT_IDENTIFIER_FIELD, None):
                setattr(self, self.OBJECT_IDENTIFIER_FIELD,
                        getattr(self, self.VERSION_IDENTIFIER_FIELD))

    def delete(self, using=None, keep_parents=False, **kwargs):
        # TODO: Fix delete implementation
        using = using or router.db_for_write(self.__class__, instance=self)
        assert self._get_pk_val() is not None, \
            "{} object can't be deleted because its {} attribute is set to " \
            "None.".format(self._meta.object_name, self._meta.pk.attname)

        collector_class = get_versioned_delete_collector_class()
        collector = collector_class(using=using)
        collector.collect([self], keep_parents=keep_parents)
        collector.delete(get_utc_now())

    def _delete_at(self, timestamp, using=None):
        """
        WARNING: This method is only for internal use, it should not be used
        from outside.

        It is used only in the case when you want to make sure a group of
        related objects are deleted at the exact same time.

        It is certainly not meant to be used for deleting an object and giving
        it a random deletion date of your liking.
        """
        if self.version_end_date is None:
            self.version_end_date = timestamp
            self.status = Versionable.STATUS_ARCHIVED
            self.save(force_update=True, using=using)
        # else:
        #     raise DeletionOfNonCurrentVersionError(
        #         'Cannot delete anything else but the current version')

    def permanent_delete(self, *args, **kwargs):
        super(Versionable, self).delete(*args, **kwargs)

    def inactivate(self, *args, **kwargs):
        """
        Mark object as inactive by setting active = False.
        """

        self.active = False
        super(Versionable, self).save()

    @property
    def is_current(self):
        return self.version_end_date is None

    @property
    def is_latest(self):
        """
        Checks if this is the latest version.

        Note that this will not check the database for a possible newer
        version.
        It simply inspects the object's in-memory state.

        :return: boolean
        """
        return self.unique_id == self.identity

    @property
    def is_terminated(self):
        """
        Checks if this version has been terminated.

        This will be true if a newer version has been created, or if the
        version has been "deleted".

        :return: boolean
        """
        return self.version_end_date is not None

    @property
    def as_of(self):
        return self._querytime.time

    @as_of.setter
    def as_of(self, time):
        self._querytime = QueryTime(time=time, active=True)

    @staticmethod
    def uuid(uuid_value=None):
        """
        Returns a uuid value that is valid to use for id and identity fields.

        :return: unicode uuid object if using UUIDFields, uuid unicode string
            otherwise.
        """
        if uuid_value:
            if not validate_uuid(uuid_value):
                raise ValueError(
                    "uuid_value must be a valid UUID version 1 object")
        else:
            uuid_value = uuid.uuid1()

        if versions_settings.VERSIONS_USE_UUIDFIELD:
            return uuid_value
        else:
            return str(uuid_value)

    def _clone_at(self, timestamp):
        """
        WARNING: This method is only for internal use, it should not be used
        from outside.

        This function is mostly intended for testing, to allow creating
        realistic test cases.
        """
        return self.clone(forced_version_date=timestamp)

    def clone(self, forced_version_date=None, in_bulk=False, clone_status=STATUS_DRAFT, keep_prev_version=False,
              clone_rels=False):
        """
        Clones a Versionable and returns a fresh copy of the original object.
        Original source: ClonableMixin snippet
        (http://djangosnippets.org/snippets/1271), with the pk/id change
        suggested in the comments

        :param clone_rels: whether to clone relations or not
        :param clone_status:
        :param forced_version_date: a timestamp; this value is usually
            set only internally!
        :param in_bulk: whether not to write this objects to the database
            already, if not necessary; this value is usually set only
            internally for performance optimization
        :param is_draft: whether the clone is in draft state or not
        :param keep_prev_version: whether to keep previous version or to make
            it archived
        :return: returns a fresh clone of the original object
            (with adjusted relations)
        """

        # TODO: To handle cloning for reverse foreign key (One To Many relationships)

        if not self.pk:
            raise ValueError('Instance must be saved before it can be cloned')

        if self.version_end_date:
            raise ValueError(
                'This is a historical item and can not be cloned.')

        if forced_version_date:
            if not self.version_start_date <= forced_version_date <= \
                   get_utc_now():
                raise ValueError(
                    'The clone date must be between the version start date '
                    'and now.')
        else:
            forced_version_date = get_utc_now()

        if self.get_deferred_fields():
            # It would be necessary to fetch the record from the database
            # again for this to succeed.
            # Alternatively, perhaps it would be possible to create a copy of
            # the object after fetching the missing fields.
            # Doing so may be unexpected by the calling code, so raise an
            # exception: the calling code should be adapted if necessary.
            raise ValueError(
                'Can not clone a model instance that has deferred fields')

        earlier_version = self

        later_version = copy.deepcopy(earlier_version)
        # Contrary to previous implementation we would assign a new UUID to every new versioned object
        later_version.id = None
        later_version.unique_id = self.uuid()
        later_version.parent = earlier_version
        later_version.version_end_date = None
        later_version.version_start_date = forced_version_date
        keep_prev_rels = keep_prev_version or clone_status in [
            self.STATUS_DRAFT, self.STATUS_PROCESSING, self.STATUS_PENDING_RELEASE
        ]

        # We would be selectively setting version_end_date for previous versions
        # Since in our case we can multiple active versions
        if not keep_prev_rels:
            # If we don't want previous version to be active as well, then archive it.
            earlier_version.version_end_date = forced_version_date
            earlier_version.status = self.STATUS_ARCHIVED

        # later_version can change status after cloning.
        # For example - When user wants to create a draft from existing published object
        #                   It would call clone on a published object with new status set as draft
        later_version.status = clone_status

        if not in_bulk:
            # This condition might save us a lot of database queries if we are
            # being called from a loop like in .clone_relations
            earlier_version.save()
            later_version.save()
        else:
            earlier_version._not_updated = True

        # This is done because currently, we are not using the status of through tables and if we do, we will have to
        # update them as well when the status of the related objects(FKs) get updated.
        clone_status = self.STATUS_PUBLISHED

        # re-create ManyToMany relations
        # TODO: To overwrite clone_relations in order to work out id join
        for field_name in self.get_all_m2m_field_names():
            if clone_rels:
                later_version.clone_relations(earlier_version, field_name,
                                                forced_version_date,
                                              keep_prev_rels=keep_prev_rels, clone_rels=clone_rels, clone_status=clone_status)

        return later_version

    def at(self, timestamp):
        """
        Force the create date of an object to be at a certain time; This
        method can be invoked only on a freshly created Versionable object.
        It must not have been cloned yet. Raises a SuspiciousOperation
        exception, otherwise.
        :param timestamp: a datetime.datetime instance
        """
        # Ensure, it's not a historic item
        if not self.is_current:
            raise SuspiciousOperation(
                "Cannot relocate this Versionable instance in time, since it "
                "is a historical item")
        # Ensure it's not a versioned item (that would lead to some ugly
        # situations...
        if not self.version_birth_date == self.version_start_date:
            raise SuspiciousOperation(
                "Cannot relocate this Versionable instance in time, since it "
                "is a versioned instance")
        # Ensure the argument is really a timestamp
        if not isinstance(timestamp, datetime.datetime):
            raise ValueError("This is not a datetime.datetime timestamp")
        self.version_birth_date = self.version_start_date = timestamp
        return self

    def clone_relations(self, clone, manager_field_name, forced_version_date, keep_prev_rels=False, clone_rels=True, clone_status=STATUS_DRAFT):
        # Source: the original object, where relations are currently
        # pointing to
        source = getattr(self,
                         manager_field_name)

        # retrieve all current m2m relations pointing the earlier version
        # filter for source_id
        m2m_rels = list(source.through.objects.filter(
            **{source.source_field.attname: clone.unique_id}))
        later_current = []
        # This is no longer needed.
        # later_current_end = []
        for rel in m2m_rels:
            # Only clone the relationship, if it is the current one
            # Otherwise, the number of pointers pointing an entry will grow
            # exponentially
            if hasattr(rel, 'is_current'):
                # Check if it is a versionable object. If it is, clone it.
                if rel.is_current:
                    if clone_rels:
                        cloned_relation = rel.clone(forced_version_date=clone.version_end_date, clone_status=clone_status,
                                      in_bulk=True, keep_prev_version=keep_prev_rels)
                        cloned_relation.parent = rel
                        cloned_relation.identity = rel.identity
                        later_current.append(cloned_relation)
                # else:
                #     later_current_end.append(rel)
            else:
                # If not a versionable object, just recreate the entry and replace the source field attribute with
                # the new object cloned/created.
                if clone_rels:
                    rel.id = None
                    rel.unique_id = uuid.uuid1()
                    later_current.append(rel)
        # Perform the bulk changes rel.clone() did not perform because of the in_bulk
        # This saves a huge bunch of SQL queries:
        # setting new source_field_names in the clones
        if clone_rels:
            [setattr(rel, source.source_field_name, self) for rel in later_current]
            source.through.objects.bulk_create(later_current)
            new_objects = source.through.objects.filter(**{source.source_field.attname: self.unique_id})
            for new_object in new_objects:
                if hasattr(new_object, 'is_current') and new_object.is_current:
                    for field_name in new_object.get_all_m2m_field_names():
                        new_object.clone_relations(
                            new_object.parent, field_name, forced_version_date=clone.version_end_date,
                            clone_status=clone_status, keep_prev_rels=keep_prev_rels
                        )

        # Deleting previous rows
        if not keep_prev_rels:
            if clone_rels:
                try:
                    source.through._meta.get_field('version_end_date')
                except FieldDoesNotExist:
                    pass
                else:
                    source.through.objects.filter(
                       id__in=[r.id for r in m2m_rels
                         if hasattr(r, '_not_updated') and r._not_updated ]).update(
                        **{'version_end_date': forced_version_date, 'status': Versionable.STATUS_ARCHIVED}
                    )
            # This is commented out because here, the later_current_end will have only those objects which are already
            # archived.
            # else:
            #     try:
            #         source.through._meta.get_field('version_end_date')
            #     except FieldDoesNotExist:
            #         pass
            #     else:
            #         source.through.objects.filter(
            #             id__in=[r.id for r in later_current_end]).update(
            #             **{'version_end_date': forced_version_date}
            #         )

    def restore(self, **kwargs):
        """
        Restores this version as a new version, and returns this new version.

        If a current version already exists, it will be terminated before
        restoring this version.

        Relations (foreign key, reverse foreign key, many-to-many) are not
        restored with the old version.  If provided in kwargs,
        (Versioned)ForeignKey fields will be set to the provided values.
        If passing an id for a (Versioned)ForeignKey, use the field.attname.
        For example:
           restore(team_id=myteam.pk)
        If passing an object, simply use the field name, e.g.:
           restore(team=myteam)

        If a (Versioned)ForeignKey is not nullable and no value is provided
        for it in kwargs, a ForeignKeyRequiresValueError will be raised.

        :param kwargs: arguments used to initialize the class instance
        :return: Versionable
        """
        if not self.pk:
            raise ValueError(
                'Instance must be saved and terminated before it can be '
                'restored.')

        if self.is_current:
            raise ValueError(
                'This is the current version, no need to restore it.')

        if self.get_deferred_fields():
            # It would be necessary to fetch the record from the database
            # again for this to succeed.
            # Alternatively, perhaps it would be possible to create a copy
            # of the object after fetching the missing fields.
            # Doing so may be unexpected by the calling code, so raise an
            # exception: the calling code should be adapted if necessary.
            raise ValueError(
                'Can not restore a model instance that has deferred fields')

        cls = self.__class__
        now = get_utc_now()
        restored = copy.copy(self)
        restored.version_end_date = None
        restored.version_start_date = now
        restored.status = Versionable.STATUS_PUBLISHED

        fields = [f for f in cls._meta.local_fields if
                  f.name not in Versionable.VERSIONABLE_FIELDS]
        for field in fields:
            if field.attname in kwargs:
                # Fake an object in order to avoid a DB roundtrip
                # This was made necessary, since assigning to the field's
                # attname did not work anymore with Django 2.0
                obj = field.remote_field.model(id=kwargs[field.attname])
                setattr(restored, field.name, obj)
            elif field.name in kwargs:
                setattr(restored, field.name, kwargs[field.name])
            elif isinstance(field, ForeignKey):
                # Set all non-provided ForeignKeys to None.  If required,
                # raise an error.
                try:
                    setattr(restored, field.name, None)
                    # Check for non null foreign key removed since Django 1.10
                    # https://docs.djangoproject.com/en/1.10/releases/1.10/
                    # #removed-null-assignment-check-for-non-null-foreign-
                    # key-fields
                    if not field.null:
                        raise ValueError
                except ValueError:
                    raise ForeignKeyRequiresValueError

        self.unique_id = self.uuid()

        with transaction.atomic():
            # If this is not the latest version, terminate the latest version
            latest = cls.objects.current_version(self, check_db=True)
            if latest and latest != self:
                latest.delete()
                restored.version_start_date = latest.version_end_date

            self.save()
            restored.save()

            # Update ManyToMany relations to point to the old version's id
            # instead of the restored version's id.
            for field_name in self.get_all_m2m_field_names():
                manager = getattr(restored,
                                  field_name)
                # returns a VersionedRelatedManager instance
                manager.through.objects.filter(
                    **{manager.source_field.attname: restored.id}).update(
                    **{manager.source_field_name: self})

            return restored

    def get_all_m2m_field_names(self):
        opts = self._meta
        rel_field_names = []
        # Create a set of through tables in order to clone each object just once.
        through_tables_set = set()
        for field in opts.many_to_many:
            if field.remote_field.through not in through_tables_set:
                through_tables_set.add(field.remote_field.through)
                rel_field_names.append(field.attname)

        through_tables_set = set()
        for rel in [
            field for field in opts.get_fields(include_hidden=True) if field.many_to_many and field.auto_created
        ]:
            if rel.through not in through_tables_set:
                through_tables_set.add(rel.through)
                rel_field_names.append(rel.get_accessor_name())

        return rel_field_names

    def detach(self):
        """
        Detaches the instance from its history.

        Similar to creating a new object with the same field values. The id and
        identity fields are set to a new value. The returned object has not
        been saved, call save() afterwards when you are ready to persist the
        object.

        ManyToMany and reverse ForeignKey relations are lost for the detached
        object.

        :return: Versionable
        """
        self.unique_id = self.identity = self.uuid()
        self.version_start_date = self.version_birth_date = get_utc_now()
        self.version_end_date = None
        return self
