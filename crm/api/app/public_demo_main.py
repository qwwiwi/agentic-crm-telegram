"""The start of the image of the public demo (``crm/public-demo/Dockerfile``).

That image is for the demo only: without ``CRM_PUBLIC_DEMO`` it does not start, so a lost setting
can never turn it into an API in the normal mode.
"""

from __future__ import annotations

from app.config import settings

if not settings.public_demo:
    raise RuntimeError("this image is the public demo: CRM_PUBLIC_DEMO must be true. "
                       "A CRM of your own is installed by crm/README.md")

from app.main import app  # noqa: E402

__all__ = ["app"]
