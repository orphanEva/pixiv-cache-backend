"""Offline configuration preflight. Never opens DB, Redis or Pixiv sessions."""
import argparse
import json
from urllib.parse import urlsplit

from pydantic import ValidationError
from pydantic_settings import SettingsError
from sqlalchemy.engine import make_url

from app.core.v10_config import V10Settings


def summarize(settings):
    return {
        'database': make_url(settings.database_url.get_secret_value()).database,
        'redis_db': int(urlsplit(settings.redis_url.get_secret_value()).path[1:]),
        'account_count': 1 + len(settings.auxiliary_accounts),
        'archive_workers': settings.archive_workers,
        'request_interval_seconds': settings.request_interval_seconds,
        'global_request_interval_seconds': settings.adapter_settings().pixiv_global_request_interval_seconds,
        'archive_high_watermark': settings.archive_capacity,
        'archive_low_watermark': settings.archive_low_watermark if settings.archive_low_watermark is not None else settings.archive_capacity*3//10,
        'compression_workers': settings.compression_workers,
        'codec_threads': settings.codec_threads,
        'sync_enabled': settings.enable_sync,
        'compression_enabled': settings.enable_compression,
        'reclaim_enabled': settings.reclaim_originals,
        'secondary_images_enabled': settings.enable_secondary_images,
        'storage_root': str(settings.storage_root),
        'mount_point': str(settings.mount_point),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', default='.env.v10')
    args = parser.parse_args(argv)
    try:
        settings = V10Settings(_env_file=args.env_file)
    except ValidationError as exc:
        # Never include values, nested input, or validation contexts.
        fields = sorted({str(err['loc'][0]) if err['loc']
                         and err['loc'][0] in V10Settings.model_fields else 'configuration'
                         for err in exc.errors(include_input=False, include_context=False)})
        print('Invalid V10 configuration; check: ' + ', '.join(fields))
        return 2
    except (SettingsError, OSError, ValueError):
        print('Invalid V10 configuration file or environment format')
        return 2
    print(json.dumps(summarize(settings), ensure_ascii=False, indent=2))
    print('OFFLINE CONFIG PASS (no connectivity or mount verification)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
