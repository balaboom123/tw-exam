"""Providers whose ``evidence`` module supplies the same publication hooks.

A provider joins a table here instead of adding a branch to each shared module.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

# ``legacy_category_targets``: maps one retained category to its reviewed posts.
CATEGORY_SUCCESSOR_PROVIDERS = (
    "teacher_recruit_taoyuan_elementary",
    "teacher_recruit_newtaipei",
    "teacher_recruit_taipei_junior",
    "teacher_recruit_taipei_elementary",
    "teacher_recruit_kaohsiung",
)
# ``validate_public_papers(complete_history=True)`` and ``reviewed_native_revisions(entries)``.
COMPLETE_HISTORY_PROVIDERS = ("post_recruit", *CATEGORY_SUCCESSOR_PROVIDERS)
# ``validate_public_papers`` over any public population, before an archive changes.
PUBLIC_MATERIAL_PROVIDERS = (
    "hce_tcu",
    "post_recruit",
    "teacher_recruit_taoyuan_elementary",
    "teacher_recruit_newtaipei",
    "teacher_recruit_taipei_junior",
    "teacher_recruit_taipei_elementary",
)


def evidence(provider_id: str) -> Any:
    return import_module(f"app.providers.{provider_id}.evidence")
