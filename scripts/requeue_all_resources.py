"""Queue unique resources from the failure ledger; dry run by default.

All observation scopes are included unless --primary-scope or --scope is supplied.
Automatic dispatch respects existing public/private routing and never bookmarks.
"""
import argparse
import asyncio
from collections import Counter

from app.core.config import get_settings
from app.core.maintenance import MaintenanceWriter
from app.core.redis_client import close_redis, get_redis
from app.db.session import SessionLocal, engine
from app.services.resource_requeue import resolve_account, requeue_page


async def main(args):
    redis = get_redis()
    totals = Counter()
    scope = args.scope
    if args.primary_scope:
        uid = get_settings().pixiv_primary_user_id.strip()
        if not uid.isdigit():
            raise SystemExit("PIXIV_PRIMARY_USER_ID is unset")
        scope = "primary:" + uid
    account = resolve_account(args.account_user_id)
    cursor = None
    try:
        while True:
            remaining = args.limit - totals["resources"] if args.limit else args.batch_size
            if remaining <= 0:
                break
            kwargs = dict(account=account, priority=args.priority, dry_run=not args.apply,
                          scope=scope, cursor=cursor, limit=min(args.batch_size, remaining),
                          include_recovered=args.include_recovered)
            async with SessionLocal() as session:
                if args.apply:
                    async with MaintenanceWriter(redis):
                        result = await requeue_page(session, redis, **kwargs)
                else:
                    result = await requeue_page(session, redis, **kwargs)
            totals.update(result["counts"])
            print(f"Processed {totals['resources']} unique resources; {totals['observations']} observations")
            cursor = result["next_cursor"]
            if cursor is None:
                break
    finally:
        await close_redis()
        await engine.dispose()
    for name, count in sorted(totals.items()):
        print(f"{name}: {count}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="Publish jobs; default is a dry run")
    parser.add_argument("--include-recovered", action="store_true")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--all-scopes", action="store_true", help="Compatibility alias; all scopes are now the default")
    scope.add_argument("--primary-scope", action="store_true")
    scope.add_argument("--scope")
    parser.add_argument("--account-user-id", help="Pin to the configured Pixiv user ID; omit for automatic dispatch")
    parser.add_argument("--limit", type=int, default=0, help="Maximum unique resources; 0 = unlimited")
    parser.add_argument("--priority", choices=("manual", "normal"), default="normal")
    parser.add_argument("--batch-size", type=int, default=200, help="Resources per transaction (1..500)")
    args = parser.parse_args()
    if args.limit < 0 or not 1 <= args.batch_size <= 500:
        parser.error("limit must be nonnegative and batch-size must be 1..500")
    asyncio.run(main(args))
