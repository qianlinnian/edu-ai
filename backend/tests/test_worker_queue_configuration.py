import pytest

from workers.celery_app import celery_app


@pytest.mark.parametrize("task,queue", [
    ("workers.grading_task.grade_submission", "grading"),
    ("workers.embedding_task.process_resource", "embedding"),
])
def test_default_worker_consumes_every_routed_task_queue(task, queue):
    routed = celery_app.amqp.router.route({}, task, args=(), kwargs={})
    consumed = celery_app.amqp.queues.consume_from
    assert routed["queue"].name == queue
    assert queue in consumed


def test_default_celery_queue_is_still_available():
    assert "celery" in celery_app.amqp.queues.consume_from
