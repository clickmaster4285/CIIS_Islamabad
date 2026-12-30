"""API of the central lists: everyone signed in reads them, only the Super Admin changes them."""

from __future__ import annotations

from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from logs.middleware import create_activity_log

from . import list_options
from .models import ListOption
from .permissions import IsGlobalAdmin


class ListsView(APIView):
    """GET /api/lists/ - every list, for the dropdowns. Hidden entries are included with active=false
    so that saved records still show their name."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        out = {kind: [] for kind in ListOption.Kind.values}
        for o in ListOption.objects.all():
            out[o.kind].append({"value": o.value, "label": o.label, "active": o.is_active})
        return Response(out)


def _row(option: ListOption, used: dict[str, int]) -> dict:
    return {
        "id": option.pk,
        "kind": option.kind,
        "value": option.value,
        "label": option.label,
        "is_active": option.is_active,
        "is_builtin": option.is_builtin,
        "modules": option.modules or [],
        "used_by": used.get(option.value, 0),
    }


class _ManageView(APIView):
    permission_classes = [IsAuthenticated, IsGlobalAdmin]

    def handle_exception(self, exc):
        if isinstance(exc, list_options.ListError):
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return super().handle_exception(exc)

    def check_editable(self):
        if not list_options.can_edit_here():
            raise list_options.ListError("The lists are managed at the head office and copied to this server.")

    def log(self, text: str):
        create_activity_log(self.request.user, self.request, text)


class ManageListsView(_ManageView):
    """GET, POST /api/lists/manage/"""

    def get(self, request):
        used = {kind: list_options.usage(kind) for kind in ListOption.Kind.values}
        return Response(
            {
                "editable": list_options.can_edit_here(),
                "options": [_row(o, used[o.kind]) for o in ListOption.objects.all()],
            }
        )

    def post(self, request):
        self.check_editable()
        kind = str(request.data.get("kind") or "")
        if kind not in ListOption.Kind.values:
            raise list_options.ListError("Unknown list.")
        option = list_options.add(
            kind,
            request.data.get("label"),
            code=request.data.get("code"),
            modules=request.data.get("modules"),
        )
        self.log(f"Added {option.get_kind_display()}: {option.label}")
        return Response(_row(option, {}), status=status.HTTP_201_CREATED)


class ManageListOptionView(_ManageView):
    """PATCH, DELETE /api/lists/manage/<id>/"""

    def patch(self, request, pk):
        self.check_editable()
        option = get_object_or_404(ListOption, pk=pk)
        before = option.label
        wanted = {k: request.data[k] for k in ("label", "is_active", "modules") if k in request.data}
        if "is_active" in wanted and not isinstance(wanted["is_active"], bool):
            raise list_options.ListError("is_active must be true or false.")
        list_options.change(option, **wanted)
        self.log(f"Changed {option.get_kind_display()}: {before} ({', '.join(wanted) or 'nothing'})")
        return Response(_row(option, list_options.usage(option.kind)))

    def delete(self, request, pk):
        self.check_editable()
        option = get_object_or_404(ListOption, pk=pk)
        list_options.remove(option)
        self.log(f"Deleted {option.get_kind_display()}: {option.label}")
        return Response(status=status.HTTP_204_NO_CONTENT)
