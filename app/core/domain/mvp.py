from typing import Dict, List, Optional, Tuple


def select_team_mvp_winner(
    team_votes: Dict[int, int],
    goals_by_uid: Dict[int, int],
    names_by_uid: Dict[int, str],
) -> Optional[int]:
    """
    Selects strictly ONE MVP winner for a team using the deterministic tie-breaker:
    1. Highest MVP vote count (descending)
    2. Most goals scored in the match (descending)
    3. Alphabetical order by player full_name (ascending)
    """
    candidates = [(uid, cnt) for uid, cnt in team_votes.items() if cnt > 0]
    if not candidates:
        return None

    candidates.sort(
        key=lambda item: (
            -item[1],
            -int(goals_by_uid.get(item[0], 0) or 0),
            (names_by_uid.get(item[0]) or "").strip().lower(),
            item[0],
        )
    )
    return candidates[0][0]


def rank_team_mvp_candidates(
    team_votes: Dict[int, int],
    goals_by_uid: Dict[int, int],
    names_by_uid: Dict[int, str],
) -> List[Tuple[int, int]]:
    """Returns team MVP candidates sorted by (votes DESC, goals DESC, name ASC)."""
    candidates = [(uid, cnt) for uid, cnt in team_votes.items() if cnt > 0]
    candidates.sort(
        key=lambda item: (
            -item[1],
            -int(goals_by_uid.get(item[0], 0) or 0),
            (names_by_uid.get(item[0]) or "").strip().lower(),
            item[0],
        )
    )
    return candidates
