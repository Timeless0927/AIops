"""AIOps SRE toolset package.

This package marker keeps local facade modules ahead of any third-party
``toolsets.py`` module that may be installed in the image site-packages.
"""

__all__ = ["audit_log", "k8s_redact"]
