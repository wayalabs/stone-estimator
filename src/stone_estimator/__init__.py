"""Inchquote: estimating and quoting for stone and countertop contractors."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("stone-estimator")
except PackageNotFoundError:  # running from a source tree without install
    __version__ = "0.0.0"

__all__ = ["__version__"]
