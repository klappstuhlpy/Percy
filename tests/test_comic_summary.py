from __future__ import annotations

from types import SimpleNamespace

import discord

from app.clients.comic import Brand
from app.cogs.comic.cog import Comics


def test_summary_card_stays_within_the_text_limit() -> None:
    comics = [
        SimpleNamespace(id=i, title=f'Comic {i}', writer='Writer', url=f'https://example.com/{"x" * 60}/{i}')
        for i in range(100)
    ]
    cog = SimpleNamespace(comic_cache=dict.fromkeys(Brand, comics))

    for brand in Brand:
        container = Comics.build_summary_container(cog, comics, brand)  # type: ignore[arg-type]
        texts = [c.content for c in container.children if isinstance(c, discord.ui.TextDisplay)]
        assert sum(map(len, texts)) <= 4000
        assert 'more' in texts[1]
