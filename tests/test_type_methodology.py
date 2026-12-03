import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.base import Base
from app.services import protocol_builder as pb


def test_60168_15_override_is_declared():
    assert pb._type_methodology_overrides().get("60168-15") == "МП 4212-114-64115539-2022"


@pytest.mark.anyio
async def test_60168_15_uses_the_methodology_from_the_type_description():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async with session_maker() as session:
        ctx = await pb.build_protocol_context(
            {
                "Заводской номер": "736027153A16",
                "Методика поверки": "МИ 2124-90",
                "КТ": "1,5",
            },
            {
                "miInfo": {
                    "singleMI": {
                        "mitypeTitle": "Манометры, вакуумметры и мановакуумметры",
                        "mitypeNumber": "60168-15",
                    }
                },
                "vriInfo": {},
            },
            None,
            session,
        )

        assert ctx["methodology_code"] == "МП 4212-114-64115539-2022"
        assert [item["code"] for item in ctx["methodology_point_items"]] == [
            "6.1",
            "7.12",
            "8.4.1",
        ]
        assert ctx["_methodology_override_warning"]

    await engine.dispose()
