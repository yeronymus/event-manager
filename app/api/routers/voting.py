import logging
from typing import Annotated, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.db.database import get_session
from app.db.models import ChatMember, Game, Signup, SignupStatus, Team, User, Vote
from app.core.services.shadow_vault import is_anonymized_alias
from app.api.auth import validate_init_data, get_user_from_init_data
from app.api.schemas import VoteRequest
from app.config import settings

logger = logging.getLogger(__name__)
router = APIRouter()

@router.get("/game/{game_id}/vote_data")
async def get_vote_data(
    game_id: int,
    initData: Annotated[Optional[str], Query()] = None,
    authorization: Annotated[Optional[str], Header()] = None,
    session: AsyncSession = Depends(get_session),
):
    raw_init = (
        authorization.split(" ", 1)[1]
        if isinstance(authorization, str) and authorization.startswith("tma ")
        else initData
    )
    if not raw_init or not validate_init_data(raw_init, settings.bot_token):
        raise HTTPException(status_code=403, detail="Invalid initData")

    user_id = get_user_from_init_data(raw_init)
    
    result = await session.execute(
         select(Signup).where(
             Signup.game_id == game_id, 
             Signup.user_id == user_id, 
             Signup.status == SignupStatus.ACTIVE
         )
    )
    if not result.scalar_one_or_none():
         raise HTTPException(status_code=403, detail="Only active players can vote")

    result = await session.execute(
        select(User, Signup, ChatMember)
        .join(Signup)
        .join(Game, Game.id == Signup.game_id)
        .outerjoin(
            ChatMember,
            (ChatMember.user_id == User.user_id) & (ChatMember.chat_id == Game.chat_id),
        )
        .where(Signup.game_id == game_id, Signup.status == SignupStatus.ACTIVE)
    )
    all_players = result.all()

    def _serialize_vote_player(row):
        if len(row) == 3:
            u, s, cm = row
        else:
            u, s = row
            cm = None
        eff_name = (
            cm.full_name
            if (cm is not None and is_anonymized_alias(getattr(cm, "full_name", None)))
            else u.full_name
        )
        return {
            "id": u.user_id,
            "name": eff_name,
            "position": s.position.value if s.position else u.player_position.value,
        }

    team_a = [_serialize_vote_player(row) for row in all_players if row[1].team == Team.A]
    team_b = [_serialize_vote_player(row) for row in all_players if row[1].team == Team.B]
    team_c = [_serialize_vote_player(row) for row in all_players if row[1].team == Team.C]
    
    result = await session.execute(
        select(Vote).where(Vote.game_id == game_id, Vote.voter_id == user_id)
    )
    existing_votes = result.scalars().all()
    has_voted = len(existing_votes) > 0
    
    return {
        "team_a": team_a,
        "team_b": team_b,
        "team_c": team_c,
        "has_voted": has_voted
    }

@router.post("/game/vote")
async def submit_vote(data: VoteRequest, session: AsyncSession = Depends(get_session)):
    if not validate_init_data(data.initData, settings.bot_token):
        raise HTTPException(status_code=403, detail="Invalid initData")
        
    user_id = get_user_from_init_data(data.initData)
    
    result = await session.execute(
        select(Signup).where(Signup.game_id == data.game_id, Signup.user_id == user_id, Signup.status == SignupStatus.ACTIVE)
    )
    if not result.scalar_one_or_none():
         raise HTTPException(status_code=403, detail="Only active players can vote")
         
    result = await session.execute(
        select(Vote).where(Vote.game_id == data.game_id, Vote.voter_id == user_id)
    )
    votes = result.scalars().all()
    if votes:
        raise HTTPException(status_code=400, detail="Already voted")
        
    if user_id in (data.mvp_team_a, data.mvp_team_b, data.mvp_team_c):
        raise HTTPException(status_code=400, detail="You cannot vote for yourself")
        
    vote_a = Vote(game_id=data.game_id, voter_id=user_id, target_id=data.mvp_team_a, vote_team=Team.A)
    vote_b = Vote(game_id=data.game_id, voter_id=user_id, target_id=data.mvp_team_b, vote_team=Team.B)
    
    session.add(vote_a)
    session.add(vote_b)
    if data.mvp_team_c is not None:
        session.add(
            Vote(
                game_id=data.game_id,
                voter_id=user_id,
                target_id=data.mvp_team_c,
                vote_team=Team.C,
            )
        )
    
    try:
        await session.commit()
    except Exception as e:
        logger.error(f"Vote error: {e}")
        raise HTTPException(status_code=500, detail="Failed to save vote")
        
    return {"status": "ok"}
