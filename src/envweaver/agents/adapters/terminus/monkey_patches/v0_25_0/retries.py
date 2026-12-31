"""Override only Tenacity stop conditions in the single-agent sandbox process."""


def install(terminus_max_retries: int | None, harbor_llm_max_retries: int | None) -> None:
    from harbor.agents.terminus_2.terminus_2 import Terminus2
    from harbor.llms.lite_llm import LiteLLM
    from tenacity import stop_after_attempt

    limits = (terminus_max_retries, harbor_llm_max_retries)
    if getattr(Terminus2, "_envweaver_retry_limits", None) == limits:
        return
    if getattr(Terminus2._query_llm, "_envweaver_context_recovery", False):
        raise RuntimeError("Cannot change retry limits after installing context recovery")

    if terminus_max_retries is not None:
        Terminus2._query_llm = Terminus2._query_llm.retry_with(
            stop=stop_after_attempt(terminus_max_retries + 1)
        )
    if harbor_llm_max_retries is not None:
        LiteLLM.call = LiteLLM.call.retry_with(stop=stop_after_attempt(harbor_llm_max_retries + 1))
    Terminus2._envweaver_retry_limits = limits
