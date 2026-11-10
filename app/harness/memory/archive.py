"""Owned archive recall policy; storage keeps original answers and evidence."""
from __future__ import annotations

import re
import time

from app.config import settings
from app.harness.memory.temporal import decay_factor, timestamp


class ArchiveMemory:
    def __init__(self, store, *, config=settings, clock=time.time):
        self.store, self.config, self.clock = store, config, clock

    def ranking_for_query(self, query: str) -> str:
        # A year in a request can mean a financial period or an archive date.
        # Avoid an age penalty without silently inventing either hard filter.
        if not getattr(self.config, 'memory_temporal_enabled', False):
            return 'historical'
        if re.search(self.config.memory_historical_query_pattern, query, re.I):
            return 'historical'
        return 'recent'

    def search(self, user_id: str, *, query: str = '', ticker: str | None = None,
               ranking: str = 'historical', created_after: str | None = None,
               created_before: str | None = None, period_end_year: int | None = None,
               offset: int = 0, limit: int = 5) -> list[dict]:
        if ranking not in ('historical', 'recent'):
            raise ValueError('ranking must be historical or recent')
        if not isinstance(query, str) or len(query) > 4096:
            raise ValueError('Invalid archive query')
        options = dict(query=query, ticker=ticker, offset=offset, limit=limit)
        for name, value in (('created_after', created_after), ('created_before', created_before),
                            ('period_end_year', period_end_year)):
            if value is not None:
                options[name] = value
        if getattr(self.config, 'memory_temporal_enabled', False) and ranking == 'recent':
            now = self.clock()

            def ranker(relevance: float, created_at: str) -> float:
                return relevance * decay_factor(
                    created_at=timestamp(created_at), now=now,
                    half_life_days=self.config.memory_archive_half_life_days,
                    blend=self.config.memory_time_blend,
                )

            options['ranker'] = ranker
        return self.store.search_research_archives(user_id, **options)
