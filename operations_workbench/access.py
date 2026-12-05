"""Access to the operations workbench."""

from kb.access import is_global_admin

ACCESS_GROUP = "运维数据工作台"


def can_query(user):
    return user.is_authenticated and user.is_active and (
        is_global_admin(user) or user.groups.filter(name=ACCESS_GROUP).exists()
    )
