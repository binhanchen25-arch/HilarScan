"""Inspect Python projects and their software and model licenses."""

from .licenses import inspect_file, inspect_project
from .report import build_report

__all__ = ['inspect_file', 'inspect_project', 'build_report']
