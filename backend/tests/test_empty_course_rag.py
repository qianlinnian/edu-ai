import pytest

from agent_core import rag_chain
from models.course import CourseResource, ResourceChunk


@pytest.mark.asyncio
@pytest.mark.parametrize("other_course_has_vectors", [False, True])
async def test_empty_course_does_not_call_embedding_service(scoped_db, monkeypatch, other_course_has_vectors):
    s = scoped_db
    if other_course_has_vectors:
        resource = CourseResource(course_id=s.b.id, name="Other course", file_type="txt", file_path="other-course.txt")
        s.db.add(resource)
        s.db.flush()
        s.db.add(
            ResourceChunk(
                course_id=s.b.id,
                resource_id=resource.id,
                chunk_index=0,
                content="Other course material",
                embedding=[1.0] + [0.0] * 1023,
            )
        )
        s.db.commit()

    async def forbidden(query):
        pytest.fail("An empty course must not spend tokens or require an embedding credential")

    monkeypatch.setattr(rag_chain, "embed_query", forbidden)
    assert await rag_chain.get_context(s.adapter, s.a.id, "Question") == ""


@pytest.mark.asyncio
async def test_unprocessed_resource_without_vectors_does_not_call_embedding(scoped_db, monkeypatch):
    s = scoped_db
    resource = CourseResource(course_id=s.a.id, name="Pending material", file_type="txt", file_path="pending.txt")
    s.db.add(resource)
    s.db.flush()
    s.db.add(ResourceChunk(course_id=s.a.id, resource_id=resource.id, chunk_index=0, content="Pending", embedding=None))
    s.db.commit()

    async def forbidden(query):
        pytest.fail("Non-indexed material must not call the embedding service")

    monkeypatch.setattr(rag_chain, "embed_query", forbidden)
    assert await rag_chain.retrieve_chunks(s.adapter, s.a.id, "Question") == []
