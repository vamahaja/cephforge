"""Shared provider helpers: batch runner, node-name generation and retry.

These utilities are used by all cloud provider implementations so they live
here instead of in a provider-specific module.

``run_in_batches``
    Batch runner with error aggregation and bounded concurrency, built on
    :mod:`concurrent.futures`.

``generate_node_name``
    Name generation for ibmc/ocpvirt nodes. It is deterministic given the same
    inputs.

``retry``
    Stdlib-only decorator: exponential backoff on listed exceptions.
    ``KeyboardInterrupt``/``SystemExit`` are never swallowed.  ``delay`` is
    injectable so tests can patch ``time.sleep`` without monkey-patching the
    module.
"""

import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import wraps
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Type,
    TypeVar,
)

from cephforge.core.exceptions import NodeError, ValidationError
from cephforge.core.logger import get_logger

logger = get_logger("providers.common")

T = TypeVar("T")


# Maximum length for the standard (ibmc/ocpvirt) names; longer names are warned.
_STANDARD_NAME_MAX = 48

# Allowed characters for standard names after joining with hyphens; anything
# outside this range is replaced with a hyphen.
_SAFE_HOSTNAME_RE = re.compile(r"[^A-Za-z0-9-]+")


def _sanitize_hostname_part(value: str) -> str:
    """Replace unsafe characters with hyphens and strip leading/trailing ones."""
    part = _SAFE_HOSTNAME_RE.sub("-", str(value)).strip("-")
    return re.sub(r"-{2,}", "-", part)


sanitize_hostname_part = _sanitize_hostname_part


def cluster_nodes(ceph_cluster: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the ``nodes`` mapping of a ``ceph-cluster`` entry.

    Raises:
        ValidationError: When ``nodes`` is present and is not a mapping.
    """
    nodes = ceph_cluster.get("nodes")
    if nodes is None:
        return {}
    if not isinstance(nodes, Mapping):
        raise ValidationError("The ceph-cluster 'nodes' section must be a mapping.")
    return nodes


def generate_node_name(
    cluster_name: str,
    instances_name: Optional[str],
    run_id: str,
    node_key: str,
    role: Any,
) -> str:
    """Return a VM name for ibmc/ocpvirt nodes.

    1. The name is built as
       ``<cluster>-[<instances_name>-]<run_id>-<node>[-<role_suffix>]``
    2. ``role_suffix`` is ``"installer"`` when the role contains ``"installer"``,
       ``"pool"`` when it contains ``"pool"`` and nothing else; otherwise empty.
    3. The result is *not* truncated – callers that use a name as a Kubernetes
       resource name should sanitise further (providers do this internally).
    4. A warning is logged when the name exceeds :data:`_STANDARD_NAME_MAX`.

    Args:
        cluster_name: Cluster name from the cluster conf (e.g. ``"ceph"``).
        instances_name: Optional ``--env`` prefix.
        run_id: Unique run id (e.g. ``"20DBDH"``).
        node_key: Node key (e.g. ``"node1"``).
        role: ``RolesContainer`` or anything iterable with role strings.

    Returns:
        A node name string.
    """
    role_suffix = ""
    if hasattr(role, "__iter__"):
        roles = list(role)
        if "installer" in roles:
            role_suffix = "installer"
        elif "pool" in roles:
            role_suffix = "pool"

    parts = [
        _sanitize_hostname_part(cluster_name),
        _sanitize_hostname_part(instances_name) if instances_name else "",
        _sanitize_hostname_part(run_id),
        _sanitize_hostname_part(node_key),
        role_suffix,
    ]
    name = "-".join(p for p in parts if p)
    if len(name) > _STANDARD_NAME_MAX:
        logger.warning(
            "[%s] WARNING – node name exceeds %d characters",
            name,
            _STANDARD_NAME_MAX,
        )
    return name


_NODE_NAME_RE = re.compile(r"([A-Za-z0-9]+)-(node\d+)(?:-(?:installer|pool))?", re.I)


def parse_node_name(name: str, prefix: str) -> Optional[Tuple[str, str]]:
    """Split a node name made by :func:`generate_node_name` into run id and node key.

    Args:
        name: Name of a VM or instance.
        prefix: ``<cluster>-`` or ``<cluster>-<env>-`` (already sanitized).

    Returns:
        ``(run id, node key)`` or None when the name does not belong to the
        prefix. The match is exact, so the systems of an env that merely
        starts with the same words (``a-b`` for ``a``) are not matched.
    """
    if not name.lower().startswith(prefix.lower()):
        return None
    match = _NODE_NAME_RE.fullmatch(name[len(prefix) :])
    if not match:
        return None
    return match.group(1), match.group(2).lower()


def select_run(runs: Iterable[str], run_id: Optional[str] = None) -> str:
    """Pick the run whose systems are inspected.

    Args:
        runs: Run ids found among the existing systems.
        run_id: Run id requested by the user (case-insensitive).

    Returns:
        The run id as found among ``runs``.

    Raises:
        NodeError: When no system, or none of the requested run, exists.
        ValidationError: When the systems of several runs exist and no run id
            was requested.
    """
    found = sorted(set(runs), key=str.lower)
    if run_id:
        for run in found:
            if run.lower() == run_id.lower():
                return run
        raise NodeError("No systems of the requested run id were found.")
    if not found:
        raise NodeError("No matching systems were found.")
    if len(found) > 1:
        raise ValidationError(
            "The systems of several runs match (run ids: "
            f"{', '.join(found)}); select one with --run-id."
        )
    return found[0]


def pick_run_nodes(
    runs: Mapping[str, Mapping[str, T]],
    wanted: Sequence[str],
    run_id: Optional[str] = None,
) -> Tuple[str, Dict[str, T]]:
    """Return the run and its systems for the node keys of a topology.

    Args:
        runs: ``{run id: {node key: system}}`` of the existing systems.
        wanted: Node keys of the topology, in order.
        run_id: Run id requested by the user.

    Returns:
        ``(run id, {node key: system})`` in the order of ``wanted``.

    Raises:
        NodeError: When no system of the run exists or a node has none.
        ValidationError: When several runs exist and none was requested.
    """
    run = select_run(runs, run_id)
    found = runs[run]
    missing = [key for key in wanted if key not in found]
    if missing:
        raise NodeError(f"Run {run} has no system for: {', '.join(missing)}.")
    return run, {key: found[key] for key in wanted}


def retry(
    exceptions: Tuple[Type[BaseException], ...],
    tries: int = 3,
    delay: float = 10.0,
    backoff: float = 2.0,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Callable:
    """Exponential-backoff retry decorator (stdlib only; no new dependency).

    Args:
        exceptions: Exception type(s) that trigger a retry.  Any other
            exception, including :class:`KeyboardInterrupt` and
            :class:`SystemExit`, propagates immediately.
        tries: Total number of attempts (not retries; e.g. ``3`` = 1 initial +
            2 retries).  Must be ≥ 1.
        delay: Initial sleep in seconds between attempts.
        backoff: Multiplier applied to *delay* after each failure.
        sleep_fn: Callable used to sleep; injectable for tests (pass a
            no-op or :func:`unittest.mock.MagicMock` to skip actual delays).

    Returns:
        A decorator.

    Example::

        @retry((NodeError, ProviderError), tries=3, delay=10)
        def create_vm(...):
            ...
    """

    def decorator(fn: Callable) -> Callable:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            remaining, current_delay = tries, delay
            while remaining > 1:
                try:
                    return fn(*args, **kwargs)
                except (KeyboardInterrupt, SystemExit):
                    raise
                except exceptions as exc:
                    logger.warning(
                        "%s raised %s, retrying in %.1fs (attempt %d/%d)",
                        fn.__qualname__,
                        type(exc).__name__,
                        current_delay,
                        tries - remaining + 1,
                        tries,
                    )
                    logger.debug(
                        "Retry detail for %s: %s",
                        fn.__qualname__,
                        exc,
                        exc_info=True,
                    )
                    sleep_fn(current_delay)
                    remaining -= 1
                    current_delay *= backoff
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def run_in_batches(
    items: List[Any],
    batch_size: int,
    worker_fn: Callable[[Any], Any],
) -> List[Any]:
    """Run ``worker_fn(item)`` concurrently, processing up to *batch_size* items
    per batch.

    Behaviour:

    * Errors from individual workers are collected across all batches and
      re-raised together as a :class:`~cephforge.core.exceptions.NodeError` after
      all batches have run, so that every failure is surfaced in one go.
    * ``batch_size`` must be a positive integer; a non-positive or
      non-integer value raises :class:`ValueError` immediately.
    * :class:`KeyboardInterrupt` / :class:`SystemExit` cancel the running
      batch and propagate.

    Args:
        items: Ordered list of items to process.
        batch_size: Maximum number of concurrent workers per batch.
        worker_fn: Callable invoked with one item at a time.

    Returns:
        A list of return values in the same order as *items* (``None`` for
        items whose worker raised).

    Raises:
        :class:`ValueError`: If *batch_size* is not a positive integer.
        :class:`~cephforge.core.exceptions.NodeError`: If one or more workers
            raised.  The message lists each failure.
    """
    if (
        isinstance(batch_size, bool)
        or not isinstance(batch_size, int)
        or batch_size < 1
    ):
        raise ValueError(f"batch_size must be a positive integer, got {batch_size!r}")

    if not items:
        return []

    results: List[Any] = [None] * len(items)
    all_errors: List[Tuple[int, Any, BaseException]] = []

    for start in range(0, len(items), batch_size):
        batch = items[start : start + batch_size]
        batch_no = (start // batch_size) + 1
        logger.info(
            "Processing batch %d with %d item(s) (batch size %d)",
            batch_no,
            len(batch),
            batch_size,
        )
        pool = ThreadPoolExecutor(max_workers=len(batch))
        interrupted = False
        try:
            future_to_idx: dict = {
                pool.submit(worker_fn, item): (start + idx)
                for idx, item in enumerate(batch)
            }
            for future in as_completed(future_to_idx):
                global_idx = future_to_idx[future]
                try:
                    results[global_idx] = future.result()
                except (KeyboardInterrupt, SystemExit):
                    raise
                except Exception as exc:
                    all_errors.append((global_idx, items[global_idx], exc))
        except (KeyboardInterrupt, SystemExit):
            interrupted = True
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            if not interrupted:
                pool.shutdown(wait=True)

    if all_errors:
        lines = []
        for idx, item, err in all_errors:
            lines.append(f"  item[{idx}] ({item!r}): {type(err).__name__}: {err}")
        raise NodeError(
            f"{len(all_errors)} worker(s) failed in run_in_batches:\n"
            + "\n".join(lines)
        )

    return results


__all__: Sequence[str] = [
    "cluster_nodes",
    "run_in_batches",
    "generate_node_name",
    "sanitize_hostname_part",
    "parse_node_name",
    "select_run",
    "pick_run_nodes",
    "retry",
]
