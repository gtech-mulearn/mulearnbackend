from django.apps import AppConfig


class UtilsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'utils'

    def ready(self):
        _connect_dynamic_access_signals()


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
