"""Nexa search API: one service that answers every music search for the bot.

Cache (Redis, with an in-memory fallback), de-duplication of identical searches, independent provider adapters
(JioSaavn, YouTube API with a quota-aware key manager, SoundCloud and YouTube through yt-dlp), a catalogue of
songs seen before, a prewarm queue with workers, rate limiting and Prometheus metrics.
Standard library only: nothing to install besides yt-dlp for the extraction adapters."""
VERSION = "1.0"
