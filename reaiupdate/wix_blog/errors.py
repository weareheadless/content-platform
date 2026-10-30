"""Errors shared by Wix Blog editorial and API modules."""


class WeeklyArticleError(RuntimeError):
    """The Wix Blog editorial workflow cannot safely proceed."""
