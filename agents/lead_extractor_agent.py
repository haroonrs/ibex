from agno.agent import Agent

from config.settings import get_settings
from llm.router import get_router
from prompts import load_prompt
from schemas import LeadList


def build_lead_extractor_agent(lead_count: int) -> Agent:
    """Single-pass lead extraction from pre-collected evidence (no tools), so a
    batch costs one model call instead of one per page visited."""
    prompt = load_prompt("lead_extractor_agent", lead_count=lead_count)
    router = get_router()
    settings = get_settings()

    return Agent(
        name=prompt["name"],
        **router.agent_kwargs(settings.LEAD_PULLER_TIER, settings.LEAD_PULLER_OPENAI_MODEL_ID),
        output_schema=LeadList,
        instructions=prompt["instructions"],
        markdown=False,
    )
