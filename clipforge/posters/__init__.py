"""Posters: one module per free-tier upload API. All fail gracefully."""
from . import facebook, instagram, tiktok, youtube  # noqa: F401

POSTERS = {
    "tiktok": tiktok,
    "youtube": youtube,
    "instagram": instagram,
    "facebook": facebook,
}
