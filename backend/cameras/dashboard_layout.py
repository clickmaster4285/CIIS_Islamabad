"""GET / PUT /api/cameras/dashboard-layout/ — the signed-in user's camera grid on the main dashboard."""

from __future__ import annotations

from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import DashboardCameraLayout

MAX_SIZE = 4


class DashboardLayoutSerializer(serializers.Serializer):
    size = serializers.IntegerField(min_value=1, max_value=MAX_SIZE)
    slots = serializers.ListField(
        child=serializers.IntegerField(min_value=1, allow_null=True), max_length=MAX_SIZE * MAX_SIZE
    )


class DashboardCameraLayoutView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        layout = DashboardCameraLayout.objects.filter(user=request.user).first()
        if layout is None:
            return Response({"saved": False, "size": 2, "slots": []})
        return Response({"saved": True, "size": layout.size, "slots": layout.slots})

    def put(self, request):
        serializer = DashboardLayoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        DashboardCameraLayout.objects.update_or_create(user=request.user, defaults=serializer.validated_data)
        return Response({"saved": True, **serializer.validated_data})
