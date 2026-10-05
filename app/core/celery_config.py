"""Celery configuration for background task processing."""

import ssl

from celery import Celery

from app.core.config import settings

# Configure Redis URL with SSL if using rediss://
redis_url = settings.redis_url
broker_use_ssl = None
backend_use_ssl = None

if redis_url and redis_url.startswith("rediss://"):
    # Heroku Redis requires SSL with CERT_NONE
    broker_use_ssl = {
        "ssl_cert_reqs": ssl.CERT_NONE,
    }
    backend_use_ssl = {
        "ssl_cert_reqs": ssl.CERT_NONE,
    }

# Create Celery app
celery_app = Celery(
    "sat_platform",
    broker=redis_url,
    backend=redis_url,
    include=[
        "app.tasks.ocr_tasks",
    ],
    broker_use_ssl=broker_use_ssl,
    redis_backend_use_ssl=backend_use_ssl,
)

# Celery configuration
celery_app.conf.update(
    # Task settings
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,

    # Result backend settings
    result_expires=86400,  # Results expire after 24 hours

    # Worker settings
    worker_prefetch_multiplier=1,  # Only prefetch one task at a time (important for long tasks)
    worker_concurrency=4,  # Number of concurrent workers

    # Task routing
    task_routes={
        "app.tasks.ocr_tasks.process_pdf_job": {"queue": "ocr"},
        "app.tasks.ocr_tasks.cancel_ocr_job": {"queue": "ocr"},
    },

    # Task time limits
    task_soft_time_limit=1800,  # 30 minute soft limit
    task_time_limit=2100,  # 35 minute hard limit

    # Task acknowledgement — ack EARLY to prevent redelivery on Redis reconnect.
    # OCR tasks are idempotent (they check job status before processing),
    # so duplicate execution is safe but wasteful.
    task_acks_late=False,
    task_reject_on_worker_lost=False,

    # Broker connection keepalive — prevent managed Redis from dropping idle connections
    broker_transport_options={
        "socket_keepalive": True,
        "socket_keepalive_options": {},
        "health_check_interval": 30,
    },
    broker_heartbeat=60,  # Send heartbeat every 60s to keep connection alive
    broker_connection_retry_on_startup=True,

    # Beat scheduler (for periodic tasks if needed)
    beat_schedule={},
)

# Optional: Configure task queues
celery_app.conf.task_queues = {
    "default": {
        "exchange": "default",
        "routing_key": "default",
    },
    "ocr": {
        "exchange": "ocr",
        "routing_key": "ocr",
    },
}
