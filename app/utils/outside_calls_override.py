"""
Outside Calls Override Utility

This module provides utilities for handling outside calls TSV file overrides.
When OUTSIDECALLSOVERRIDE=true, the system will look for a manual override file
at lexicon/outside_calls.tsv and use it instead of the generated outside calls.

This is useful when:
- PyPGx and HLA calling are disabled in the pipeline
- Manual genotype calls need to be provided (e.g., from external testing)
- CYP2D6, HLA-A, HLA-B, MT-RNR1 calls from orthogonal methods
"""

import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

# Default override file path - in lexicon directory for version control
DEFAULT_OVERRIDE_PATH = "lexicon/outside_calls.tsv"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def is_override_enabled() -> bool:
    """Check if outside calls override is enabled.

    The single source of truth for OUTSIDECALLSOVERRIDE. Every other reader --
    including app/main.py, which used to keep its own ``_env_flag`` parse -- must
    call this rather than reach for the environment again.

    Whitespace is stripped: ``OUTSIDECALLSOVERRIDE='true '`` is a trailing-space
    typo in a ``.env`` file, not a request to disable the override, and silently
    ignoring a hand-curated lexicon/outside_calls.tsv is an expensive way to find
    that out.

    Resolved on demand rather than captured into a module-level constant: this
    module is imported (via app.pharmcat.pharmcat_client) from app/main.py's
    import block, which runs before that file's load_dotenv(), so a constant here
    would snapshot a pre-.env environment.

    Returns:
        True if override is enabled, False otherwise
    """
    raw = os.getenv("OUTSIDECALLSOVERRIDE")
    if raw is None:
        return False
    return raw.strip().lower() in _TRUTHY


def get_override_file_path() -> Optional[str]:
    """
    Get the path to the outside calls override file if it exists and override is enabled.

    Returns:
        Path to the override file if it exists and override is enabled, None otherwise
    """
    if not is_override_enabled():
        logger.debug("Outside calls override is disabled")
        return None

    # Try multiple path resolution strategies
    possible_paths = [
        DEFAULT_OVERRIDE_PATH,
        "/data/lexicon/outside_calls.tsv",
        os.path.join(os.getcwd(), DEFAULT_OVERRIDE_PATH),
        os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            DEFAULT_OVERRIDE_PATH,
        ),
    ]

    for path in possible_paths:
        if os.path.exists(path):
            logger.info(f"Found outside calls override file: {path}")
            return path

    logger.warning(
        f"Outside calls override is enabled but no override file found at any of these locations: {possible_paths}"
    )
    return None
