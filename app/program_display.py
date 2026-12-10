"""Display labels for existing funding programs."""

ULTRAFLEX_PROGRAM_KEY = "small_business_fast_working_capital"
ULTRAFLEX_PROGRAM_NAME = "UltraFlex Term Loan"
_PREVIOUS_ULTRAFLEX_NAMES = (
    "Fast Working Capital Loan",
    "Quidity 2 Yrs Working Capital Loan",
    "Quidity 2 Yrs Working Capital",
)


def program_display_name(program_key: str | None, name: str | None) -> str | None:
    """Project the rebrand for existing files without changing their stored snapshots."""
    if program_key == ULTRAFLEX_PROGRAM_KEY and name in _PREVIOUS_ULTRAFLEX_NAMES:
        return ULTRAFLEX_PROGRAM_NAME
    return name
