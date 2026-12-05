from celery import Celery
from kombu import Queue
from core.config import get_settings

settings = get_settings()

celery_app = Celery(
    "eduai",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Shanghai",
    enable_utc=True,
    task_track_started=True,
    broker_connection_timeout=3,
    broker_transport_options={"socket_connect_timeout": 3, "socket_timeout": 3},
    task_queues=(Queue("celery"), Queue("grading"), Queue("embedding")),
    task_routes={
        "workers.grading_task.*": {"queue": "grading"},
        "workers.embedding_task.*": {"queue": "embedding"},
    },
)

# 发现任务
celery_app.autodiscover_tasks(["workers"])
celery_app.conf.imports = (
    "workers.grading_task",
    "workers.embedding_task",
    "workers.job_task",
)
