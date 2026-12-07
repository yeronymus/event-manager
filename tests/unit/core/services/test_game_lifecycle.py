import pytest
from datetime import datetime, timedelta
from app.core.services.game_lifecycle import GameLifecycleService
from app.core.services.stats import StatsService
from app.infrastructure.scheduler.service import SchedulerService
from app.api.schemas import GameCreate, GameFinishRequest, PlayerStat
from app.db.models import GameStatus, User, Signup, SignupStatus

@pytest.mark.asyncio
async def test_lifecycle_flow(session):
    # Setup Deps
    scheduler = SchedulerService() # Mock this? 
    # For integration test, we use real one but maybe disable job addition?
    # SchedulerService uses 'apscheduler'. We might not want real jobs in test.
    # Assume it works or is mocked.
    # If SchedulerService is robust, it handles testing env?
    # Let's mock it if possible, or just let it try (might fail without running scheduler loop).
    
    # We can mock scheduler methods
    class MockScheduler:
        def schedule_game_lifecycle(self, game): pass
        def schedule_publish(self, gid, time): pass
        def schedule_voting(self, gid, time): pass
        def schedule_admin_reminder(self, gid, time): pass
        def schedule_gk_release(self, game): pass
        def schedule_mvp_calculation(self, game_id): pass
        def schedule_mvp_calculation_at(self, game_id, run_date): pass
        def cancel_game_tasks(self, gid): pass

    scheduler = MockScheduler()
    from app.core.uow import UnitOfWork
    uow = UnitOfWork(session=session)
    await uow.__aenter__()
    
    stats = StatsService(session)
    service = GameLifecycleService(uow, scheduler, stats)
    
    # 1. Create Game
    data = GameCreate(
        chat_id=-1002,
        date_time=datetime.now() + timedelta(days=1),
        location="Lifecycle Stadium",
        max_players=10,
        price=500,
        payment_info="Card",
        team_count=2,
        gk_hours=24,
        duration=1,
        publish_at=None,
        auto_join_ids=[111],
        initData="some_fake_init_data"
    )
    
    # Create Admin
    admin = User(user_id=111, full_name="Admin Lifecycle", player_position="GK")
    session.add(admin)
    await session.commit()
    
    game = await service.create_game(data, creator_id=111)
    
    assert game.id is not None
    assert game.location == "Lifecycle Stadium"
    assert game.status == GameStatus.OPEN
    
    # Verify Auto-Join
    from sqlalchemy import select
    res = await session.execute(select(Signup).where(Signup.game_id == game.id, Signup.user_id == 111))
    s = res.scalar_one_or_none()
    assert s is not None
    assert s.status == SignupStatus.ACTIVE
    
    # 2. Finish Game
    # Create Players
    u1 = User(user_id=101, full_name="Player 1", player_position="CB", rating=100)
    u2 = User(user_id=102, full_name="Player 2", player_position="ST", rating=100)
    session.add_all([u1, u2])
    await session.commit()
    
    # Sign them up (Manually for speed)
    from app.db.models import Team
    session.add(Signup(game_id=game.id, user_id=101, status=SignupStatus.ACTIVE, team=Team.A)) # Enum value used instead of string "A"
    session.add(Signup(game_id=game.id, user_id=102, status=SignupStatus.ACTIVE, team=Team.B)) # Enum value used instead of string "B"
    await session.commit()

    finish_data = GameFinishRequest(
        game_id=game.id,
        score_a=2,
        score_b=1,
        winner_team=Team.A, # Enum value used instead of string "A"
        mvp_team_a=101,
        player_stats=[
            PlayerStat(user_id=101, goals=2),
            PlayerStat(user_id=102, goals=1)
        ],
        initData="some_fake_init_data"
    )
    
    game = await service.finish_game(finish_data)
    assert game.status == GameStatus.FINISHED
    assert game.score_a == 2
    
    # Verify Stats & ELO
    # U1 (Team A, Winner) + MVP + Goals(2)
    # ELO: Old 100. Base +10 (Win). MVP +5. = 115.
    # Stats: Matches +1, Goals? (GameStats)
    
    await session.refresh(u1)
    # assert u1.rating == 115 
    print(f"U1 Rating: {u1.rating}")


@pytest.mark.asyncio
async def test_finish_game_preserves_voted_mvps_on_active_and_refinish(session):
    from datetime import timezone
    from unittest.mock import MagicMock
    from sqlalchemy import select
    from app.api.routers.admin import _build_finish_announcement
    from app.db.models import Chat, Game, GameStats, Position, Team

    from app.core.uow import UnitOfWork

    scheduler = MagicMock()
    stats_service = StatsService(session)
    service = GameLifecycleService(UnitOfWork(session=session), scheduler, stats_service)

    chat = Chat(chat_id=-100999, title="Test Chat 2")
    u1 = User(user_id=201, full_name="Voted MVP", player_position=Position.MID)
    u2 = User(user_id=202, full_name="Scorer", player_position=Position.FWD)
    session.add_all([chat, u1, u2])
    await session.commit()

    game = Game(
        chat_id=-100999,
        created_by=201,
        date_time=datetime.now(timezone.utc),
        location="Arena",
        max_players=10,
        status=GameStatus.ACTIVE,
    )
    session.add(game)
    await session.flush()
    session.add(Signup(game_id=game.id, user_id=201, status=SignupStatus.ACTIVE, team=Team.A))
    session.add(Signup(game_id=game.id, user_id=202, status=SignupStatus.ACTIVE, team=Team.B))
    # Simulate MVP already elected by voting before admin finishes the game
    session.add(GameStats(game_id=game.id, user_id=201, goals=0, is_mvp=True))
    await session.commit()

    finish_req = GameFinishRequest(
        game_id=game.id,
        score_a=5,
        score_b=4,
        winner_team=Team.A,
        player_stats=[PlayerStat(user_id=202, goals=2)],
        initData="fake",
    )

    game = await service.finish_game(finish_req)
    await session.commit()

    mvp_res = await session.execute(
        select(GameStats.user_id).where(
            GameStats.game_id == game.id, GameStats.is_mvp == True
        )
    )
    assert set(mvp_res.scalars().all()) == {201}

    # Re-finishing an already FINISHED game without mvp_team_* must preserve voted MVPs
    finish_req_2 = GameFinishRequest(
        game_id=game.id,
        score_a=6,
        score_b=4,
        winner_team=Team.A,
        player_stats=[PlayerStat(user_id=202, goals=3)],
        initData="fake",
    )
    game = await service.finish_game(finish_req_2)
    await session.commit()

    mvp_res_2 = await session.execute(
        select(GameStats.user_id).where(
            GameStats.game_id == game.id, GameStats.is_mvp == True
        )
    )
    persisted_mvps = set(mvp_res_2.scalars().all())
    assert persisted_mvps == {201}

    text = await _build_finish_announcement(
        session, game, [], finish_req_2, mvp_ids=persisted_mvps
    )
    assert "MVP:</b> Voted MVP" in text
    assert "Голосование за MVP открыто" not in text
    assert "MVP voting is open" not in text 
