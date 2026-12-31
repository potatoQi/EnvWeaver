"""Load only patches verified against the installed Harbor version."""

from importlib.metadata import version


def install(
    *, terminus_max_retries: int | None = None, harbor_llm_max_retries: int | None = None
) -> None:
    """Install process-local patches; reject unverified Harbor versions."""
    installed = version("harbor")
    if installed != "0.25.0":
        raise ValueError(f"No verified Terminus monkey patches for Harbor {installed}")

    from .v0_25_0.context_recovery import install as install_context_recovery

    if terminus_max_retries is not None or harbor_llm_max_retries is not None:
        from .v0_25_0.retries import install as install_retries

        # Context recovery must wrap the complete retry loop, including its final failure.
        install_retries(terminus_max_retries, harbor_llm_max_retries)
    install_context_recovery()
