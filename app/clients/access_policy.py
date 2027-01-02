"""Explicit public-work admission for auxiliary archive accounts."""
from app.core.errors import PrimaryArchiveRequired, PixivRestrictedError


def require_public_work(detail) -> None:
    if isinstance(detail, dict) and detail.get('visible') is False:
        raise PixivRestrictedError('Auxiliary account cannot access this work')
    # No inference from account-relative visibility alone. Missing fields fail closed.
    if not isinstance(detail, dict) or type(detail.get('restrict')) is not int or detail['restrict'] != 0 or detail.get('visible') is not True:
        raise PrimaryArchiveRequired('Work is not explicitly confirmed public')
