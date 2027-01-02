from dataclasses import dataclass


@dataclass
class Track:
    title: str
    url: str
    duration: int = 0
    thumbnail: str = ""
    requested_by: int = 0
    requested_name: str = ""
    # "youtube" (anything yt-dlp can open) | "saavn" | "file" (Telegram file) | "query" (resolved when played)
    source: str = "youtube"
    took: float = 0.0  # seconds from request to first sound (log channel)
    via: str = ""  # where the audio really came from: YouTube / JioSaavn / Telegram file (for the log channel)
    stream_url: str = ""  # direct audio URL (JioSaavn) or local path (Telegram file)
    video: bool = False  # play as video in the video chat
    queued_mid: int = 0  # message id of its "queued" card, removed when it starts playing
    views: int = 0  # YouTube view count when the search gave it (used to prefer the popular, original upload)
    error: str = ""  # why the last attempt to get a stream failed: blocked | unavailable | failed
    language: str = ""  # JioSaavn's language tag (hindi, bhojpuri, punjabi, english, ...) when the source gives it
    year: int = 0  # release year when the source gives it
    plays: int = 0  # JioSaavn play count when the source gives it
    cover_src: str = ""  # where the card's picture came from (log channel)
    pinned: bool = False  # the song catalogs named this exact upload: ranking must not move it down
    note: str = ""  # a remark for the log (e.g. "audio_only": a video was asked for but YouTube gave sound only)
    ytdlp_only: bool = False  # the trending radio: always YouTube through yt-dlp (never JioSaavn)

    @staticmethod
    def source_for(url: str) -> str:
        if url.startswith("saavn:"):
            return "saavn"
        if url.startswith("search:"):
            return "query"
        return "youtube"
