"""Global workflow metadata endpoints.

Serves the built-in default workflow configuration so clients no longer need
to keep a verbatim local copy (previously duplicated in the frontend's
``src/utils/workflowConfig.ts``).  Steps are annotated with server-computed
metadata (``is_mastering_related``) via
``app.track_serializers.annotate_workflow_step_metadata``.
"""

import copy

from fastapi import APIRouter, Depends

from app.models.user import User
from app.schemas.schemas import WorkflowConfigSchema, WorkflowPresetRead
from app.security import get_current_user
from app.track_serializers import annotate_workflow_step_metadata
from app.workflow_defaults import DEFAULT_WORKFLOW_CONFIG, WORKFLOW_PRESETS

router = APIRouter(prefix="/api/workflow", tags=["workflow"])


@router.get("/default-config", response_model=WorkflowConfigSchema)
def get_default_workflow_config(
    current_user: User = Depends(get_current_user),
) -> WorkflowConfigSchema:
    """Return the built-in default workflow config for new albums."""
    return annotate_workflow_step_metadata(
        WorkflowConfigSchema(**copy.deepcopy(DEFAULT_WORKFLOW_CONFIG))
    )


@router.get("/presets", response_model=list[WorkflowPresetRead])
def get_workflow_presets(
    current_user: User = Depends(get_current_user),
) -> list[WorkflowPresetRead]:
    """Return built-in validated workflow presets for quick album setup."""
    presets: list[WorkflowPresetRead] = []
    for preset in WORKFLOW_PRESETS:
        config_schema = annotate_workflow_step_metadata(
            WorkflowConfigSchema(**copy.deepcopy(preset["workflow_config"]))
        )
        presets.append(
            WorkflowPresetRead(
                id=preset["id"],
                name_zh=preset["name_zh"],
                name_en=preset["name_en"],
                description_zh=preset["description_zh"],
                description_en=preset["description_en"],
                workflow_config=config_schema,
            )
        )
    return presets
