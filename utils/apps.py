from django.apps import AppConfig


class UtilsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'utils'

    def ready(self):
        _connect_dynamic_access_signals()
        _connect_verified_roles_signals()


def _connect_dynamic_access_signals():
    """
    Keep the cached dynamic access lists (utils.permission.get_dynamic_access) in
    step with grants that change outside the dynamic management API: deleting a
    user or role removes their DynamicUser / DynamicRole rows through Django's
    cascade (which sends post_delete for each), and renaming a role changes the
    title the cache holds. The API itself already calls invalidate_dynamic_access.
    """
    from django.db.models.signals import post_delete, post_save

    from db.user import DynamicRole, DynamicUser, Role

    def invalidate(sender, **kwargs):
        from utils.permission import invalidate_dynamic_access
        invalidate_dynamic_access()

    for model in (DynamicRole, DynamicUser):
        post_delete.connect(invalidate, sender=model, weak=False,
                            dispatch_uid=f"dynamic_access_invalidate_{model.__name__}_delete")
    post_save.connect(invalidate, sender=Role, weak=False, dispatch_uid="dynamic_access_invalidate_role_save")


def _connect_verified_roles_signals():
    """
    Keep the cached verified roles (utils.permission.verified_role_titles) in
    step with role links. Every role check reads that cache, so a granted,
    verified, deactivated or removed link must clear it for its user. Deleting
    a user or role removes their links through Django's cascade, which sends
    post_delete for each. Renaming a role changes the title cached for everyone
    holding it. bulk_create and QuerySet.update send no signals: callers of
    those invalidate themselves.
    """
    from django.db.models.signals import post_delete, post_save, pre_save

    from db.user import Role, UserRoleLink

    def link_changed(sender, instance, **kwargs):
        from utils.permission import invalidate_verified_roles
        invalidate_verified_roles(instance.user_id)

    def remember_title(sender, instance, **kwargs):
        instance._mu_old_title = (
            Role.objects.filter(pk=instance.pk).values_list("title", flat=True).first()
            if instance.pk else None
        )

    def role_renamed(sender, instance, created, **kwargs):
        old = getattr(instance, "_mu_old_title", None)
        if created or old is None or old == instance.title:
            return
        from utils.permission import invalidate_verified_roles
        holders = UserRoleLink.objects.filter(role_id=instance.pk).values_list(
            "user_id", flat=True
        )
        invalidate_verified_roles(*set(holders))

    post_save.connect(link_changed, sender=UserRoleLink, weak=False,
                      dispatch_uid="verified_roles_invalidate_link_save")
    post_delete.connect(link_changed, sender=UserRoleLink, weak=False,
                        dispatch_uid="verified_roles_invalidate_link_delete")
    pre_save.connect(remember_title, sender=Role, weak=False,
                     dispatch_uid="verified_roles_role_old_title")
    post_save.connect(role_renamed, sender=Role, weak=False,
                      dispatch_uid="verified_roles_invalidate_role_rename")
