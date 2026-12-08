"""Read the page layouts of a long statement on several processor cores.

Turning a PDF page into words and lines is by far the slowest step (about 0.7 s a page), and every
page is independent, so long statements are split between worker processes. Short ones are read
in the calling process, where starting workers would cost more than it saves.
"""
from __future__ import annotations

import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from analyser.readers.layout import PageGeometry, page_geometry_sets
from analyser.unlock import open_statement

MIN_PAGES = 12  # shorter statements are not worth the worker start-up time
MAX_WORKERS = 8
# Workers start as new processes. A forked copy of the bot (the Linux default) inherits locks other threads
# hold at that moment and can freeze for ever, and the bot then answers nobody.
START = multiprocessing.get_context("spawn")


Key = tuple[float, bool]  # (y_tolerance, use_text_flow): the settings that change a page's layout


def _read_pages(args: tuple) -> list[list[PageGeometry]]:
    """For each page from `first` to `last`: its layout under every key, from one parse of the page."""
    path, password, first, last, keys = args
    with open_statement(path, password) as pdf:
        return [page_geometry_sets(pdf.pages[i], keys) for i in range(first, last)]


def page_layouts(path: str | Path, password: str | None, page_count: int,
                 keys: list[Key]) -> dict[Key, list[PageGeometry]] | None:
    """Every page's layout in order, for each key, parsing each page once. None when the caller should
    read the pages itself (a short statement, or a single core)."""
    workers = min(MAX_WORKERS, os.cpu_count() or 1, page_count // 4)
    if page_count < MIN_PAGES or workers < 2 or not keys:
        return None
    keys = list(keys)
    step = -(-page_count // workers)  # ceil: one contiguous block of pages per worker
    jobs = [(str(path), password, a, min(a + step, page_count), keys) for a in range(0, page_count, step)]
    try:
        with ProcessPoolExecutor(max_workers=len(jobs), mp_context=START) as pool:
            pages = [sets for block in pool.map(_read_pages, jobs) for sets in block]
    except Exception:  # a worker could not start or died: the slower single-process read still works
        return None
    return {key: [sets[k] for sets in pages] for k, key in enumerate(keys)}


def page_geometries(path: str | Path, password: str | None, page_count: int,
                    y_tolerance: float = 3, use_text_flow: bool = False) -> list[PageGeometry] | None:
    """Layouts of every page in order under one setting, or None when the caller should read the pages itself."""
    key = (y_tolerance, use_text_flow)
    found = page_layouts(path, password, page_count, [key])
    return found[key] if found else None
