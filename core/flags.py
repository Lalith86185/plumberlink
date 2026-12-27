"""Tiny env-based feature flags (no paid flag service)."""
from django.conf import settings


def enabled(name):
    return name in getattr(settings, "FEATURE_FLAGS", set())
