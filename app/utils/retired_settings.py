"""Settings an older .env still carries that no longer do anything.

Each version ZaroPGx runs is written out in compose.yml, so the checkout decides what
runs. Until 0.4.8 these names were read from .env, where they stayed at whatever an
install was made with while the code moved on. compose.yml no longer reads them and the
app no longer lets them change a reported version, so a line left in .env is inert; it
is named once at startup so nobody edits it expecting an effect.
"""

from __future__ import annotations

import os
from typing import List, Mapping, Optional

#: Read from .env until 0.4.8. The checkout decides each now.
RETIRED_VERSION_SETTINGS = (
    "ZAROPGX_TAG",
    "PHARMCAT_VERSION",
    "HAPI_FHIR_TAG",
    "ZAROPGX_VERSION",
    "HAPI_FHIR_VERSION",
)


def retired_in_use(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    """The retired names this environment sets to something, in declaration order."""
    env = os.environ if environ is None else environ
    return [name for name in RETIRED_VERSION_SETTINGS if (env.get(name) or "").strip()]


def warning(names: List[str]) -> str:
    return (
        f"{', '.join(names)} in .env no longer do anything: compose.yml names every "
        "version, so the checkout decides what runs. The lines can be removed."
        if len(names) > 1
        else f"{names[0]} in .env no longer does anything: compose.yml names every "
        "version, so the checkout decides what runs. The line can be removed."
    )
