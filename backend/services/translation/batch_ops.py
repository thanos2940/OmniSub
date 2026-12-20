"""
Batch operations for translation and comparison workflows.
"""

from services.translation.batch_runner import (
    _process_retranslation_for_comparison as _shared_process_retranslation_for_comparison,
)
from services.translation_service import auto_export_translated_subtitle


async def _process_retranslation_for_comparison(
    job_id: str,
    project_name: str,
    episode_name: str,
    target_lang: str,
    model_name: str,
    comparison_key: str,
) -> None:
    """Retranslates an episode in-place with 1-click revert capability, and exports."""
    await _shared_process_retranslation_for_comparison(
        job_id=job_id,
        project_name=project_name,
        episode_name=episode_name,
        target_lang=target_lang,
        model_name=model_name,
        comparison_key=comparison_key,
        apply_in_place=True,
        auto_export_fn=auto_export_translated_subtitle,
    )
