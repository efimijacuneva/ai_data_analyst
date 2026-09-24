"""Create the configured bucket if it does not exist.

Local development only (run by the `storage-init` Compose service). On AWS the
bucket is provisioned by Terraform and the application role cannot create
buckets (least privilege), so this is never run there.

    python -m app.services.storage.init_bucket
"""

import logging

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.services.storage.s3 import S3ObjectStorage

logger = logging.getLogger(__name__)


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if settings.s3_endpoint_url is None:
        raise SystemExit("Refusing to create buckets without S3_ENDPOINT_URL (AWS uses Terraform).")
    storage = S3ObjectStorage.from_settings(settings)
    created = storage.ensure_bucket()
    logger.info("bucket_ready", extra={"bucket": storage.bucket, "bucket_created": created})


if __name__ == "__main__":
    main()
