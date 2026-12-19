"""Registry mapping cloud names to provider classes.

Usage::

    from cephforge.providers.factory import get_provider

    provider = get_provider("ibmc", cloud_cred=cred_dict)

The registry is populated at import time by calling :func:`register_provider`
for each built-in provider.  Third-party providers can call
:func:`register_provider` after importing this module.
"""

from typing import Any, Dict, Optional, Type

from cephforge.core.exceptions import UnsupportedCloudError
from cephforge.core.logger import get_logger
from cephforge.providers.base import CloudProvider

logger = get_logger("providers.factory")

# Cloud name → provider class
_REGISTRY: Dict[str, Type[CloudProvider]] = {}

# Clouds whose support is intentionally absent (used for a clear error message).
_UNSUPPORTED_BUT_KNOWN = ("aws",)


def register_provider(cls: Type[CloudProvider]) -> Type[CloudProvider]:
    """Register *cls* in the provider registry under ``cls.name``.

    Args:
        cls: A concrete :class:`~cephforge.providers.base.CloudProvider`
             subclass with a ``name`` class attribute.

    Returns:
        *cls* unchanged (so this can be used as a class decorator).

    Raises:
        :class:`TypeError`: If *cls* is not a subclass of
            :class:`~cephforge.providers.base.CloudProvider`.
        :class:`ValueError`: If *cls* does not have a ``name`` attribute.
    """
    if not (isinstance(cls, type) and issubclass(cls, CloudProvider)):
        raise TypeError(f"{cls!r} is not a subclass of CloudProvider")
    name = getattr(cls, "name", None)
    if not name:
        raise ValueError(
            f"Provider class {cls.__name__!r} must define a 'name' class attribute"
        )
    if name in _REGISTRY:
        logger.debug("Re-registering provider for cloud %r", name)
    _REGISTRY[name] = cls
    logger.debug("Registered provider %r for cloud %r", cls.__name__, name)
    return cls


def get_provider(
    provider: Optional[str] = None,
    credentials: Optional[Dict[str, Any]] = None,
    custom_config: Optional[Dict[str, str]] = None,
    *,
    cloud: Optional[str] = None,
    cloud_cred: Optional[Dict[str, Any]] = None,
    **kwargs: Any,
) -> CloudProvider:
    """Return an instantiated provider for *provider* (or *cloud*).

    Args:
        provider: Provider name (e.g. ``"ibmc"``, ``"ocpvirt"``).
            ``"aws"`` is not supported; it will raise
            :class:`~cephforge.core.exceptions.UnsupportedCloudError` with a
            clear message.
        credentials: Loaded credentials mapping (from ``--credentials``).
        custom_config: Parsed ``--custom-config`` values.
        cloud: Alias for *provider*.
        cloud_cred: Alias for *credentials*.
        **kwargs: Additional keyword arguments forwarded to the provider
            constructor.

    Returns:
        An instantiated :class:`~cephforge.providers.base.CloudProvider`.

    Raises:
        :class:`~cephforge.core.exceptions.UnsupportedCloudError`: If the provider is
            not registered. The message lists the supported provider names.
    """
    target = provider or cloud or ""
    creds = credentials if credentials is not None else cloud_cred
    cls = _REGISTRY.get(target)
    if cls is None:
        supported = sorted(_REGISTRY)
        if target in _UNSUPPORTED_BUT_KNOWN:
            detail = f"'{target}' was explicitly dropped from this tool."
        else:
            detail = f"'{target}' is not a registered provider."
        raise UnsupportedCloudError(
            f"{detail} Supported providers: {', '.join(supported)}."
        )
    return cls(
        cloud_cred=creds or {},
        custom_config=custom_config or {},
        **kwargs,
    )


def registered_providers() -> list:
    """Return a sorted list of registered provider names."""
    return sorted(_REGISTRY)


registered_clouds = registered_providers


# Import the provider modules here so they can call register_provider.
# The imports are deferred to the bottom of this module to avoid circular
# import issues (providers import from base, which is already loaded).

from cephforge.providers import ibmc, ocpvirt, onecloud  # noqa: E402, F401
