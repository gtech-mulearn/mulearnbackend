"""factory_boy factories for characterization tests: the smallest valid rows, nothing more.

Audit columns (created_by, updated_by) point at the system user, which the MySQL tier keeps in
place (the root conftest).
"""

import uuid

import factory
from django.conf import settings

from db.organization import Organization, UserOrganizationLink
from db.task import InterestGroup, TaskList, TaskType, Wallet
from db.user import Role, User, UserRoleLink


def system_user_id():
    return settings.SYSTEM_ADMIN_ID


class UserFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = User

    id = factory.LazyFunction(lambda: str(uuid.uuid4()))
    muid = factory.Sequence(lambda n: f"characterization-{n}@mulearn")
    full_name = factory.Sequence(lambda n: f"Characterization User {n}")
    email = factory.Sequence(lambda n: f"characterization-{n}@example.com")


class WalletFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Wallet

    id = factory.LazyFunction(lambda: str(uuid.uuid4()))
    user = factory.SubFactory(UserFactory)
    created_by_id = factory.LazyFunction(system_user_id)
    updated_by_id = factory.LazyFunction(system_user_id)


class RoleFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Role
        django_get_or_create = ("title",)

    id = factory.LazyFunction(lambda: str(uuid.uuid4()))
    title = "Student"
    created_by_id = factory.LazyFunction(system_user_id)
    updated_by_id = factory.LazyFunction(system_user_id)


class UserRoleLinkFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = UserRoleLink

    id = factory.LazyFunction(lambda: str(uuid.uuid4()))
    user = factory.SubFactory(UserFactory)
    role = factory.SubFactory(RoleFactory)
    verified = True
    created_by_id = factory.LazyFunction(system_user_id)


class OrganizationFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Organization

    id = factory.LazyFunction(lambda: str(uuid.uuid4()))
    title = factory.Sequence(lambda n: f"Characterization College {n}")
    code = factory.Sequence(lambda n: f"CHC{n}")
    org_type = "College"
    created_by_id = factory.LazyFunction(system_user_id)
    updated_by_id = factory.LazyFunction(system_user_id)


class UserOrganizationLinkFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = UserOrganizationLink

    id = factory.LazyFunction(lambda: str(uuid.uuid4()))
    user = factory.SubFactory(UserFactory)
    org = factory.SubFactory(OrganizationFactory)
    verified = True
    created_by_id = factory.LazyFunction(system_user_id)


class InterestGroupFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = InterestGroup

    id = factory.LazyFunction(lambda: str(uuid.uuid4()))
    name = factory.Sequence(lambda n: f"Characterization IG {n}")
    code = factory.Sequence(lambda n: f"CIG{n}")
    status = "active"
    created_by_id = factory.LazyFunction(system_user_id)
    updated_by_id = factory.LazyFunction(system_user_id)


class TaskTypeFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = TaskType
        django_get_or_create = ("title",)

    id = factory.LazyFunction(lambda: str(uuid.uuid4()))
    title = "General"
    created_by_id = factory.LazyFunction(system_user_id)
    updated_by_id = factory.LazyFunction(system_user_id)


class TaskListFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = TaskList

    id = factory.LazyFunction(lambda: str(uuid.uuid4()))
    hashtag = factory.Sequence(lambda n: f"#characterization-task-{n}")
    title = factory.Sequence(lambda n: f"Characterization Task {n}")
    karma = 50
    type = factory.SubFactory(TaskTypeFactory)
    created_by_id = factory.LazyFunction(system_user_id)
    updated_by_id = factory.LazyFunction(system_user_id)
