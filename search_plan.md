# Music search rollout plan

[search.md](search.md) records the original incident and provider chain.

1. Deploy the music API with artwork and indexer modes. Artwork uses a
   1.5-second server budget. The indexer mode has a 27-second server budget
   and can retry transient provider errors within that budget.
2. Deploy RadioPoint and panel history with artwork-only responses. Each
   asks for image URLs with a two-second request timeout.
3. Deploy `content_indexer` with its explicit indexer mode and a 30-second
   lookup timeout. With online search enabled, verify that it stores missing
   album and ISRC values on the media library row.
4. Verify a transient provider failure takes a bounded retry for the indexer,
   while a history lookup still returns the available images promptly.

The panel backfill proposal was superseded by enrichment during indexing.
