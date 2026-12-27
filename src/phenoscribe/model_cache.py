"""Compatibility with the pinned Hugging Face Hub cache on Windows."""


def download_snapshot(download, *args, **kwargs):
    try:
        return download(*args, **kwargs)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Concurrent downloads can see a provisional True during the Hub's
        # symlink probe. The finished probe selects copy mode on the next call.
        return download(*args, **kwargs)
