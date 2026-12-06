from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.course import Course


async def get_course_or_404(db: AsyncSession, course_id: int, *, for_update: bool = False, for_key_share: bool = False) -> Course:
    statement = select(Course).where(Course.id == course_id)
    if for_update:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    elif for_key_share:
        statement = statement.with_for_update(read=True, key_share=True).execution_options(populate_existing=True)
    result = await db.execute(statement)
    course = result.scalar_one_or_none()
    if course is None:
        raise HTTPException(status_code=404, detail="Course not found")
    return course
