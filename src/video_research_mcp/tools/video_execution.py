"""Run the current analysis caller inside an explicit request budget."""

from __future__ import annotations

from ..errors import make_tool_error
from ..execution_budget import ExecutionBudget
from ..job_execution import job_submission
from ..models.execution import ExecutionLimits
from .video_core import analyze_video
from .video_plan import bounded_contents


def cache_bypass_effects(uses_file_api: bool) -> dict:
    """Declare cache effects that can remain during ordinary source preparation."""
    return {
        "result": "bypassed",
        "identity_registry": "bypassed",
        "context_prewarm": "bypassed",
        "upload_cache": "checked_or_populated_by_file_api_preparation"
        if uses_file_api
        else "not_used",
    }


async def execute_bounded_video(
    plan: dict,
    limits: ExecutionLimits,
    instruction: str,
    output_schema: dict | None,
    thinking_level: str,
) -> dict:
    """Return full evidence plus reconciled usage, including failures and unknowns."""
    budget = ExecutionBudget(limits)
    receipt = {}
    try:
        contents = bounded_contents(plan, instruction, limits)
        source = plan["remote_payloads"][0]["source"]
        local = source["kind"] == "local_file"
        with budget.activate(), job_submission():
            result = await analyze_video(
                contents,
                instruction=instruction,
                content_id=source["sha256"] if local else source["uri"],
                source_label=source["path"] if local else source["uri"],
                output_schema=output_schema,
                thinking_level=thinking_level,
                model=plan["models"][0],
                use_cache=False,
                video_receipt=receipt,
                local_filepath=source["path"] if local else "",
            )
        if budget.violation:
            raise ValueError(
                "Provider exceeded reserved tokens; further budgeted execution is blocked"
            )
    except Exception as exc:
        result = make_tool_error(exc)
        if receipt:
            result["video_receipt"] = receipt
        if any(call["kind"] == "generate_content" for call in budget.calls):
            result.update(retryable=False, hint="Check execution_usage before any new submission.")
    result["execution_usage"] = budget.report()
    result["cache_effects"] = cache_bypass_effects(False)
    return result
