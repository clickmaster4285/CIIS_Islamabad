"""Central lists: roles, locations, BPS and transfer offices (System Configuration > Lists & Options).

Every check of "is this a valid role / location" asks here, so a new entry works everywhere at once.
The head office owns the lists: each change is published and city servers copy it with the reference pull.
"""

from __future__ import annotations

import logging
import re

from django.db import transaction
from django.db.models import Count, Max

from .list_defaults import LOCATIONS, ROLES
from .models import ListOption, Staff, User
from .module_catalog import normalize_allowed_modules

logger = logging.getLogger(__name__)

Kind = ListOption.Kind
REFERENCE_TYPE = "list_options"
_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_CODE_MAX = {Kind.ROLE: 30, Kind.LOCATION: 20}  # length of User.role / User.location
_FALLBACK = {Kind.ROLE: ROLES, Kind.LOCATION: LOCATIONS}
_STAFF_FIELD = {Kind.BPS: "bps", Kind.TRANSFER_FROM: "transferred_from", Kind.TRANSFER_TO: "transferred_to"}


class ListError(ValueError):
    """The change is not allowed; the text is shown to the user."""


# ---------------------------------------------------------------- reading


def labels(kind: str, *, include_hidden: bool = False) -> dict[str, str]:
    """{stored value: label}, in list order."""
    rows = list(ListOption.objects.filter(kind=kind).values_list("value", "label", "is_active"))
    known = {value for value, _label, _active in rows}
    out = {value: label for value, label, active in rows if active or include_hidden}
    for value, label in _FALLBACK.get(kind, ()):
        if value not in known:
            out[value] = label
    return out


def is_valid(kind: str, value: str, *, current: str = "") -> bool:
    """A hidden entry stays valid for the record that already has it."""
    return bool(value) and (value == current or value in labels(kind))


def label_for(kind: str, value: str) -> str:
    return labels(kind, include_hidden=True).get(value) or (value or "").replace("_", " ")


def role_modules(role: str) -> list[str]:
    """Modules a self-made role opens; built-in roles have their own fixed pages."""
    row = ListOption.objects.filter(kind=Kind.ROLE, value=role, is_builtin=False).first()
    return normalize_allowed_modules(row.modules) if row else []


def usage(kind: str) -> dict[str, int]:
    """How many users / employees have each value now."""
    if kind == Kind.ROLE or kind == Kind.LOCATION:
        rows, field = User.objects.filter(is_deleted=False), str(kind)
    else:
        rows, field = Staff.objects.filter(is_deleted=False), _STAFF_FIELD[kind]
    return dict(rows.exclude(**{field: ""}).values_list(field).annotate(n=Count("pk")).order_by())


def _in_use(option: ListOption) -> bool:
    """Any record at all, also deleted ones, that would be left pointing at nothing."""
    if option.kind == Kind.ROLE:
        return User.objects.filter(role=option.value).exists()
    if option.kind != Kind.LOCATION:
        return Staff.objects.filter(**{_STAFF_FIELD[option.kind]: option.value}).exists()
    from cameras.models import Camera
    from city_sync.models import SyncSite
    from warehouse.models import Warehouse

    code = option.value
    return (
        User.objects.filter(location=code).exists()
        or Staff.objects.filter(location_code=code).exists()
        or SyncSite.objects.filter(location_code=code).exists()
        or Warehouse.objects.filter(location_code=code).exists()
        or Camera.objects.filter(location=code).exists()
    )


# ---------------------------------------------------------------- changing


def can_edit_here() -> bool:
    """City servers get the lists from the head office."""
    from city_sync.identity import is_city

    return not is_city()


def _clean_label(kind: str, raw, *, exclude_pk=None) -> str:
    label = re.sub(r"\s+", " ", str(raw or "")).strip()
    if len(label) < 2:
        raise ListError("Enter a name of at least 2 characters.")
    if len(label) > (300 if kind in (Kind.TRANSFER_FROM, Kind.TRANSFER_TO) else 60):
        raise ListError("The name is too long.")
    if ListOption.objects.filter(kind=kind, label__iexact=label).exclude(pk=exclude_pk).exists():
        raise ListError(f"“{label}” is already in this list.")
    return label


def _value_from(kind: str, label: str, code) -> str:
    if kind in _CODE_MAX:
        value = re.sub(r"[^A-Z0-9]+", "_", str(code or label).upper()).strip("_")
        if not _CODE_RE.match(value):
            raise ListError("The code must start with a letter and use only A-Z, 0-9 and _.")
        if len(value) > _CODE_MAX[kind]:
            raise ListError(f"The code can have at most {_CODE_MAX[kind]} characters. Enter a shorter one.")
        return value
    if kind == Kind.BPS:
        value = re.sub(r"^BPS[\s-]*", "", label, flags=re.IGNORECASE).strip()
        if not value or len(value) > 10:
            raise ListError("Enter a scale such as BPS-23 (at most 10 characters after BPS-).")
        return value
    return label


@transaction.atomic
def add(kind: str, label, *, code="", modules=None) -> ListOption:
    label = _clean_label(kind, label)
    value = _value_from(kind, label, code)
    if ListOption.objects.filter(kind=kind, value__iexact=value).exists():
        raise ListError(f"{value} is already in this list.")
    last = ListOption.objects.filter(kind=kind).aggregate(m=Max("sort_order"))["m"] or 0
    option = ListOption.objects.create(
        kind=kind,
        value=value,
        label=label,
        modules=normalize_allowed_modules(modules or []) if kind == Kind.ROLE else [],
        sort_order=last + 1,
    )
    publish_after_commit(kind)
    return option


@transaction.atomic
def change(option: ListOption, *, label=None, is_active=None, modules=None) -> ListOption:
    if label is not None and label != option.label:
        option.label = _clean_label(option.kind, label, exclude_pk=option.pk)
        if option.kind in (Kind.TRANSFER_FROM, Kind.TRANSFER_TO):
            _rename_on_staff(option, option.label)
    if is_active is not None and bool(is_active) != option.is_active:
        if not is_active:
            _check_may_hide(option)
        option.is_active = bool(is_active)
    if modules is not None:
        if option.kind != Kind.ROLE or option.is_builtin:
            raise ListError("Only roles you added have their own module list.")
        _set_role_modules(option, normalize_allowed_modules(modules))
    option.save()
    publish_after_commit(option.kind)
    return option


@transaction.atomic
def remove(option: ListOption) -> None:
    if option.is_builtin:
        raise ListError("This one is part of the program and cannot be deleted. Switch it off instead.")
    if _in_use(option):
        raise ListError("It is still used by saved records. Switch it off instead: old records keep it.")
    option.delete()
    publish_after_commit(option.kind)


def _check_may_hide(option: ListOption) -> None:
    from city_sync.identity import location_code

    if option.kind == Kind.ROLE and option.value == "ADMIN":
        raise ListError("The Super Admin role cannot be switched off.")
    if option.kind == Kind.LOCATION and option.value == location_code():
        raise ListError("This is the location of this server and cannot be switched off.")


def _rename_on_staff(option: ListOption, new: str) -> None:
    """Transfer offices are stored as text, so correcting the name corrects the employees too."""
    if ListOption.objects.filter(kind=option.kind, value__iexact=new).exclude(pk=option.pk).exists():
        raise ListError(f"“{new}” is already in this list.")
    field = _STAFF_FIELD[option.kind]
    for staff in Staff.objects.filter(**{field: option.value}):
        setattr(staff, field, new)
        staff.save(update_fields=[field])  # save(), not update(): city sync listens to it
    option.value = new


def _set_role_modules(option: ListOption, modules: list[str]) -> None:
    """Users who still have the role's old modules follow; a user with their own choice keeps it."""
    old = normalize_allowed_modules(option.modules)
    for user in User.objects.filter(role=option.value, is_deleted=False):
        if sorted(user.allowed_modules or []) == sorted(old):
            user.allowed_modules = modules
            user.save(update_fields=["allowed_modules"])
    option.modules = modules


# ---------------------------------------------------------------- head office -> cities


def publish_after_commit(kind: str) -> None:
    from city_sync.identity import is_hq

    if is_hq():
        transaction.on_commit(lambda: _publish(kind))


def _publish(kind: str) -> None:
    from city_sync.reference_sync import publish_reference

    fields = ("value", "label", "is_active", "modules", "sort_order")
    try:
        publish_reference(
            entity_type=REFERENCE_TYPE,
            entity_key=str(kind),
            payload={"options": list(ListOption.objects.filter(kind=kind).values(*fields))},
        )
    except Exception:
        logger.exception("Could not publish the %s list to the cities", kind)


@transaction.atomic
def apply_from_head_office(kind: str, payload: dict) -> None:
    """City side: make the list equal to the head office's. Removed entries are only hidden here,
    because this city may still have records with them."""
    options = payload.get("options") if isinstance(payload, dict) else None
    if kind not in Kind.values or not options:
        return
    seen = []
    for item in options:
        value = str(item.get("value") or "")
        if not value or len(value) > _CODE_MAX.get(kind, 300):
            continue
        seen.append(value)
        row, _created = ListOption.objects.get_or_create(kind=kind, value=value, defaults={"label": value})
        row.label = str(item.get("label") or value)[:300]
        row.is_active = bool(item.get("is_active", True))
        row.sort_order = int(item.get("sort_order") or 0)
        if kind == Kind.ROLE and not row.is_builtin:
            _set_role_modules(row, normalize_allowed_modules(item.get("modules")))
        row.save()
    ListOption.objects.filter(kind=kind).exclude(value__in=seen).update(is_active=False)
