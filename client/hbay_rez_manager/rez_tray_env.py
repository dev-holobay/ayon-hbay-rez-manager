"""Make python packages of a rez request importable in the running tray.

Similar to the ``pre_set_rez_env`` launch hook, but instead of preparing a
DCC launch environment it resolves a rez request and applies it to the
current python process only:

- resolved ``PYTHONPATH`` entries are appended to ``sys.path``
- new resolved ``PATH`` entries are registered as DLL directories
  (Windows, ``os.add_dll_directory``) so compiled modules find their DLLs

``os.environ`` is intentionally NOT modified. Applications launched from the
tray build their environment from ``os.environ``, so touching it would leak
the tray resolve into every DCC launch.

The full resolved environment is kept in memory and can be retrieved via
``get_tray_rez_environ`` e.g. to run a subprocess inside the tray resolve.
"""
import json
import logging
import os
import shutil
import subprocess
import sys

logger = logging.getLogger(__name__)

# Resolve the request and print the resolved environment as JSON.
# A failed resolve prints the reason to stderr and exits non-zero.
_RESOLVE_SCRIPT = """
import json, sys
from rez.resolved_context import ResolvedContext
ctx = ResolvedContext(sys.argv[1:])
if not ctx.success:
    sys.stderr.write("Rez resolve failed: %s\\n" % ctx.failure_description)
    sys.exit(1)
python_variant = ctx.get_resolved_package("python")
print(json.dumps({
    "environ": ctx.get_environ(),
    "python_root": python_variant.root if python_variant else None,
}))
"""

_tray_rez_environ: dict[str, str] = {}
# keep handles alive, the dll directory is removed once the handle is gone
_dll_directory_handles = []


def get_tray_rez_environ() -> dict[str, str]:
    """Return a copy of the resolved tray rez environment (empty if none)."""
    return dict(_tray_rez_environ)


def _with_tray_python(packages: list[str]) -> list[str]:
    """Pin the request to the python version the tray is running on.

    Compiled modules must match the interpreter that imports them, so unless
    the request already contains a ``python`` request we add
    ``python-<major>.<minor>`` of the current interpreter.
    TODO: revisit once rez supports 'provides' for the host python.
    """
    def _name(request: str) -> str:
        # strip weak/conflict prefixes and version part: "~python-3.11" -> python
        name = request.lstrip("~!")
        for sep in ("-", "=", "<", ">", "+", "@", "#"):
            name = name.split(sep, 1)[0]
        return name

    if any(_name(p) == "python" for p in packages):
        return list(packages)
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    return [*packages, f"python-{version}"]


def resolve_rez_environ(packages: list[str]) -> dict:
    """Resolve rez packages.

    Returns:
        dict: ``{"environ": {...}, "python_root": str | None}``

    The resolve runs with the current process environment, so it respects
    ``REZ_CONFIG_FILE`` / rez on ``PATH`` set up by the addon.

    Raises:
        RuntimeError: When rez is not found or the resolve fails.
    """
    rez_exe = shutil.which("rez", path=os.environ.get("PATH"))
    if not rez_exe:
        raise RuntimeError("'rez' executable not found on PATH")

    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    result = subprocess.run(
        [rez_exe, "python", "-c", _RESOLVE_SCRIPT, *packages],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        **kwargs,
    )
    if result.returncode != 0:
        output = "\n".join(filter(None, (result.stdout, result.stderr)))
        raise RuntimeError(
            f"Rez resolve failed for packages: {' '.join(packages)}\n{output}"
        )

    # rez might log to stdout before our json, the json is the last line
    return json.loads(result.stdout.strip().splitlines()[-1])


def _split_paths(value: str) -> list[str]:
    return [p for p in (value or "").split(os.pathsep) if p]


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def extend_current_process_with_rez_request(packages: list[str],
                                            log=None) -> list[str]:
    """Apply a rez request to the current python process only.

    Returns:
        list[str]: Paths that were newly added to ``sys.path``.
    """
    log = log or logger
    packages = [p.strip() for p in packages if p and p.strip()]
    if not packages:
        return []

    packages = _with_tray_python(packages)
    log.info(f"Resolving tray rez request: {packages}")
    result = resolve_rez_environ(packages)
    rez_environ = result["environ"]
    python_root = result.get("python_root")
    _tray_rez_environ.clear()
    _tray_rez_environ.update(rez_environ)

    # PYTHONPATH -> sys.path
    existing = {_norm(p) for p in sys.path if p}
    added = []
    for path in _split_paths(rez_environ.get("PYTHONPATH", "")):
        if _norm(path) not in existing:
            sys.path.append(path)
            existing.add(_norm(path))
            added.append(path)
            log.debug(f"Added to sys.path: {path}")

    # PATH -> dll directories (only entries the resolve added). The rez python
    # package itself is skipped, the tray already runs its own interpreter.
    if hasattr(os, "add_dll_directory"):
        current_path = {_norm(p) for p in _split_paths(os.environ.get("PATH"))}
        python_root = _norm(python_root) if python_root else None
        for path in _split_paths(rez_environ.get("PATH", "")):
            if _norm(path) in current_path or not os.path.isdir(path):
                continue
            if python_root and _norm(path).startswith(python_root):
                continue
            try:
                _dll_directory_handles.append(os.add_dll_directory(path))
                log.debug(f"Added dll directory: {path}")
            except OSError:
                log.warning(f"Could not add dll directory: {path}",
                            exc_info=True)

    log.info(
        f"Tray rez request {packages} added {len(added)} path(s) to sys.path"
    )
    return added
