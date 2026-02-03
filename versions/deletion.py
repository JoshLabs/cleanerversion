from collections import Counter
from django.db.models import query_utils
from django.db.models.deletion import (
    attrgetter, signals, sql, transaction,
    CASCADE,
    Collector,
)

import versions.models


class VersionedCollector(Collector):
    """
    A Collector that can be used to collect and delete Versionable objects.
    The delete operation for Versionable objects is Versionable._delete_at,
    which does not delete the record, it updates it's version_end_date to be
    the timestamp passed to the delete() method.

    Since non-versionable and versionable objects can be related, the delete()
    method handles both of them.  The standard Django behaviour is kept for
    non-versionable objects.  For versionable objects, no pre/post-delete
    signals are sent.  No signal is sent because the object is not being
    removed from the database.  If you want the standard signals to be sent,
    or custom signals, create a subclass of this class and override
    versionable_pre_delete() and/or versionable_post_delete(), and in your
    settings file specify the dotted path to your custom class as a
    string, e.g.:
    VERSIONED_DELETE_COLLECTOR_CLASS =
        'myapp.deletion.CustomVersionedCollector'
    """

    def can_fast_delete(self, objs, from_field=None):
        """Do not fast delete anything"""
        return False

    def is_versionable(self, model):
        return hasattr(model, 'VERSION_IDENTIFIER_FIELD') and \
               hasattr(model, 'OBJECT_IDENTIFIER_FIELD')

    def delete(self, timestamp):
        # sort instance collections
        for model, instances in self.data.items():
            self.data[model] = sorted(instances, key=attrgetter("pk"))

        # if possible, bring the models in an order suitable for databases that
        # don't support transactions or cannot defer constraint checks until
        # the end of a transaction.
        self.sort()
        
        # number of objects deleted for each model label
        deleted_counter = Counter()

        with transaction.atomic(using=self.using, savepoint=False):
            # send pre_delete signals, but not for versionables
            for model, obj in self.instances_with_model():
                if not model._meta.auto_created:
                    # if self.is_versionable(model):
                    #     # By default, no signal is sent when deleting a
                    #     # Versionable.
                    #     self.versionable_pre_delete(obj, timestamp)
                    # else:
                    signals.pre_delete.send(
                        sender=model, 
                        instance=obj, 
                        using=self.using,
                        origin=self.origin,
                    )

            # do not do fast deletes
            if self.fast_deletes:
                raise RuntimeError("No fast_deletes should be present; "
                                   "they are not safe for Versionables")

            # update fields
            for (field, value), instances_list in self.field_updates.items():
                model = field.model
                updates = []
                objs = []
                
                for instances in instances_list:
                    if self.is_versionable(model):
                        # Do not set the foreign key to null, which can be the
                        # behaviour (depending on DB backend) for the default
                        # CASCADE on_delete method.
                        # In the case of a SET.. method, clone before
                        # changing the value (if it hasn't already been cloned)
                        updated_instances = []
                        if not (isinstance(
                                    field,
                                    versions.fields.VersionedForeignKey) and
                                field.remote_field.on_delete == CASCADE) and field.name not in model.UNCHECKED_FIELDS:
                            for instance in instances:
                                # Create new clone only when version is currently active.
                                if not instance.version_end_date:
                                    # Clone before updating
                                    cloned = instance.clone(clone_rels=True)
                                    if instance.status == versions.models.Versionable.STATUS_PUBLISHED:
                                        cloned._published = True
                                        cloned.parent = instance
                                        cloned.save()
                                    updated_instances.append(cloned)
                        
                        if updated_instances:
                            objs.extend(updated_instances)
                    else:
                        # Handle non-versionable models
                        if (
                            isinstance(instances, versions.models.models.QuerySet)
                            and instances._result_cache is None
                        ):
                            updates.append(instances)
                        else:
                            objs.extend(instances)
                
                # Apply updates
                if updates:
                    from functools import reduce
                    from operator import or_
                    combined_updates = reduce(or_, updates)
                    combined_updates.update(**{field.name: value})
                    
                if objs:
                    query = sql.UpdateQuery(model)
                    query.update_batch(
                        list({obj.pk for obj in objs}), 
                        {field.name: value}, 
                        self.using
                    )

            # reverse instance collections
            for instances in self.data.values():
                instances.reverse()

            # delete instances
            for model, instances in self.data.items():
                if self.is_versionable(model):
                    count = 0
                    for instance in instances:
                        if not instance.version_end_date:
                            self.versionable_delete(instance, timestamp)
                            count += 1
                            if not model._meta.auto_created:
                                # By default, no signal is sent when deleting a
                                # Versionable.
                                self.versionable_post_delete(instance, timestamp)
                    if count:
                        deleted_counter[model._meta.label] += count
                else:
                    query = sql.DeleteQuery(model)
                    pk_list = [obj.pk for obj in instances]
                    count = query.delete_batch(pk_list, self.using)
                    if count:
                        deleted_counter[model._meta.label] += count

                    if not model._meta.auto_created:
                        for obj in instances:
                            signals.post_delete.send(
                                sender=model, 
                                instance=obj, 
                                using=self.using,
                                origin=self.origin,
                            )

        # update collected instances
        for (field, value), instances_list in self.field_updates.items():
            for instances in instances_list:
                for obj in instances:
                    setattr(obj, field.attname, value)

        # Do not set Versionable object ids to None, since they still do have
        # an id.
        # Instead, set their version_end_date.
        for model, instances in self.data.items():
            is_versionable = self.is_versionable(model)
            for instance in instances:
                if is_versionable:
                    setattr(instance, 'version_end_date', timestamp)
                else:
                    setattr(instance, model._meta.pk.attname, None)
        
        return sum(deleted_counter.values()), dict(deleted_counter)

    def related_objects(self, related_model, related_fields, objs):
        """
        Get a QuerySet of the related model to objs via related fields.
        """
        from versions.models import Versionable

        if issubclass(related_model, Versionable):
            qs = related_model.objects.current
        else:
            qs = related_model._base_manager
        
        predicate = query_utils.Q.create(
            [(f"{related_field.name}__in", objs) for related_field in related_fields],
            connector=query_utils.Q.OR,
        )
        return qs.using(self.using).filter(predicate)

    def versionable_pre_delete(self, instance, timestamp):
        """
        Override this method to implement custom behaviour.  By default,
        does nothing.

        :param Versionable instance:
        :param datetime timestamp:
        """
        pass

    def versionable_post_delete(self, instance, timestamp):
        """
        Override this method to implement custom behaviour.  By default,
        does nothing.

        :param Versionable instance:
        :param datetime timestamp:
        """
        pass

    def versionable_delete(self, instance, timestamp):
        """
        Soft-deletes the instance, setting it's version_end_date to timestamp.

        Override this method to implement custom behaviour.

        :param Versionable instance:
        :param datetime timestamp:
        """
        instance._delete_at(timestamp, using=self.using)
