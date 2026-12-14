"""
Room-allotment rules for the Techfest hospi desk.

Pure logic, no database code, so it can be tested on its own.
Boys and girls of a group are planned separately, each with the same rules.

For a group needing n beds of one gender:
  1. EXACT ROOM   - an empty room whose capacity is exactly n.
  2. WHOLE ROOMS  - split across empty rooms whose capacities add up exactly to n
                    (no strangers in their rooms). Fewest rooms, then fewest
                    hostels, then earliest hostel in the fill order, then
                    lowest room numbers.
  3. FILL GAPS    - put as many as possible into empty rooms (same preferences),
                    then place the rest:
                      a. a room whose free beds == remaining people
                      b. else one room with enough free beds (smallest such room)
                      c. else spread over rooms, biggest free space first
Rooms are always considered in fill order: hostel order, then room number.
"""

from itertools import product
from room_ids import room_sort_key


def _sort_key(room):
    return (room["horder"], not room.get("cleaning", True), room_sort_key(room["room"]))


def _combo_candidates(empty_rooms, n, exact):
    """
    Choose empty rooms whose capacities add up to n (exact=True) or to as much
    as possible without going over n (exact=False).
    Rooms are grouped by (hostel, capacity); from each group we always take the
    lowest-numbered rooms, so rooms of a group stay next to each other.
    Returns a list of rooms, or None.
    """
    groups = {}
    for r in sorted(empty_rooms, key=_sort_key):
        groups.setdefault((r["horder"], r["hostel"], r["cap"]), []).append(r)
    keys = sorted(groups)
    ranges = [range(0, min(len(groups[k]), n // k[2]) + 1) for k in keys]

    best, best_score = None, None
    for counts in product(*ranges):
        total = sum(c * k[2] for c, k in zip(counts, keys))
        if total == 0 or total > n or (exact and total != n):
            continue
        used = [(c, k) for c, k in zip(counts, keys) if c]
        hostels = sorted({k[0] for _, k in used})
        score = (
            -total,                    # fill as many as possible (matters when not exact)
            sum(c for c, _ in used),   # fewest rooms
            len(hostels),              # fewest hostels -> group stays together
            hostels,                   # earliest hostels in fill order
            [room_sort_key(groups[k][0]["room"]) for _, k in used],  # lowest room numbers
        )
        if best_score is None or score < best_score:
            best_score = score
            best = [r for c, k in used for r in groups[k][:c]]
    return best


def _plan_within_hostel(rooms, n, allow_gap_spread=True):
    """Allocate n beds within a single hostel's rooms."""
    rooms = sorted(rooms, key=_sort_key)
    empty = [r for r in rooms if r["free"] == r["cap"]]

    # 1. exact single empty room
    for r in empty:
        if r["cap"] == n:
            return [(r, n)]

    # 2. whole empty rooms that add up exactly to n
    combo = _combo_candidates(empty, n, exact=True)
    if combo:
        return [(r, r["cap"]) for r in combo]

    # 3. fill empty rooms as much as possible, then place the rest
    combo = _combo_candidates(empty, n, exact=False) or []
    plan = [(r, r["cap"]) for r in combo]
    left = n - sum(c for _, c in plan)
    chosen = {id(r) for r, _ in plan}
    others = [r for r in rooms if id(r) not in chosen]

    # 3a. a room with exactly the free beds needed
    for r in others:
        if r["free"] == left:
            return plan + [(r, left)]
    # 3b. one room that fits them all (smallest free space that still fits)
    fits = [r for r in others if r["free"] > left]
    if fits:
        r = min(fits, key=lambda x: (x["free"], _sort_key(x)))
        return plan + [(r, left)]
    # 3c. spread out, biggest free space first
    if not allow_gap_spread:
        return None
    for r in sorted(others, key=lambda x: (-x["free"], _sort_key(x))):
        if left == 0:
            break
        take = min(r["free"], left)
        plan.append((r, take))
        left -= take
    return plan if left == 0 else None


def _plan_single_phase(rooms, n):
    """Plan n beds using the given eligible rooms (single-hostel first, then cross-hostel)."""
    if n <= 0:
        return []
    rooms = [r for r in rooms if r["free"] > 0]
    if sum(r["free"] for r in rooms) < n:
        return None

    by_hostel = {}
    for r in rooms:
        by_hostel.setdefault((r["horder"], r["hostel"]), []).append(r)

    # 1a. Prefer keeping the entire group in ONE hostel WITHOUT splitting into partial 1-bed gaps
    for key in sorted(by_hostel):
        hrooms = sorted(by_hostel[key], key=_sort_key)
        if sum(r["free"] for r in hrooms) >= n:
            sub = _plan_within_hostel(hrooms, n, allow_gap_spread=False)
            if sub is not None:
                return sub

    # 1b. Still prefer ONE hostel even if it must spread across partial gaps
    for key in sorted(by_hostel):
        hrooms = sorted(by_hostel[key], key=_sort_key)
        if sum(r["free"] for r in hrooms) >= n:
            sub = _plan_within_hostel(hrooms, n, allow_gap_spread=True)
            if sub is not None:
                return sub

    # 2. Fallback: only split across hostels if NO single hostel has >= n free beds
    plan = []
    remaining = n
    for key in sorted(by_hostel):
        if remaining == 0:
            break
        hrooms = sorted(by_hostel[key], key=_sort_key)
        hfree = sum(r["free"] for r in hrooms)
        if hfree <= remaining:
            # Finish this entire hostel before moving to the next
            for r in hrooms:
                plan.append((r, r["free"]))
            remaining -= hfree
        else:
            sub = _plan_within_hostel(hrooms, remaining)
            if sub is None:
                return None
            plan.extend(sub)
            remaining = 0
    return plan if remaining == 0 else None


def _is_fragmented_single(room):
    """Return True when a partially occupied room has exactly 1 remaining usable bed."""
    return room["free"] == 1 and room["free"] < room["cap"]


def _plan_solo(rooms_subset):
    """For n == 1: prefer fragmented single-bed gaps in fill order, else normal allocation."""
    if not rooms_subset:
        return None
    frag = [r for r in sorted(rooms_subset, key=_sort_key) if _is_fragmented_single(r)]
    if frag:
        return [(frag[0], 1)]
    return _plan_single_phase(rooms_subset, 1)


def _plan_group(rooms_subset, n):
    """For n >= 2: avoid fragmented single-bed gaps across the entire fill order before using them."""
    if not rooms_subset:
        return None
    non_frag = [r for r in rooms_subset if not _is_fragmented_single(r)]
    plan = _plan_single_phase(non_frag, n)
    if plan is not None:
        return plan
    return _plan_single_phase(rooms_subset, n)


def plan_gender(rooms, n):
    """
    rooms: list of dicts with keys hostel, horder, room, cap, free, and optional priority (1 or 2).
           (only rooms of the right gender, with their CURRENT free beds).
    n: number of people of this gender in the group.
    Phase 1 (Priority 1 only):
      - Solo (n == 1): prefer fragmented single-bed gaps in fill order, else normal Priority 1.
      - Group (n >= 2): try Priority 1 excluding fragmented single beds across all hostels first;
        if that cannot fit all n, retry Priority 1 including fragmented single beds.
    Phase 2 (Global Priority 2 fallback when Priority 1 total free < n):
      - Use all eligible Priority 1 beds plus minimum needed Priority 2 beds using the same rules.
    """
    if n <= 0:
        return []
    rooms = [r for r in rooms if r["free"] > 0]
    if sum(r["free"] for r in rooms) < n:
        return None

    p1_rooms = [r for r in rooms if r.get("priority", 1) == 1]
    p1_plan = _plan_solo(p1_rooms) if n == 1 else _plan_group(p1_rooms, n)
    if p1_plan is not None:
        return p1_plan

    # Phase 2: Global Priority 2 fallback (maximize Priority 1 beds, minimize Priority 2 beds)
    p1_free = sum(r["free"] for r in p1_rooms)
    need_p2 = n - p1_free
    p2_rooms = [r for r in rooms if r.get("priority", 1) == 2]
    p2_plan = _plan_solo(p2_rooms) if need_p2 == 1 else _plan_group(p2_rooms, need_p2)
    if p2_plan is None:
        return None
    p1_part = [(r, r["free"]) for r in sorted(p1_rooms, key=_sort_key)]
    return p1_part + p2_plan


def plan_gender_partial(rooms, n):
    """
    Plan as many eligible beds as possible up to `n` using the canonical
    `plan_gender` rules.

    Returns `(plan, feasible_count)`:
    - `( [], 0 )` when `n <= 0`
    - `( None, 0 )` when 0 eligible beds are available
    - `( plan, feasible )` where `1 <= feasible <= n`
    """
    if n <= 0:
        return [], 0
    eligible = [
        r for r in (rooms or [])
        if r.get("free", 0) > 0 and r.get("cleaning", True) and r.get("lock_put", True)
    ]
    total_free = sum(r["free"] for r in eligible)
    feasible = min(n, total_free)
    if feasible <= 0:
        return None, 0
    plan = plan_gender(eligible, feasible)
    if plan is not None:
        return plan, feasible
    # Defensive fallback if a smaller count fits
    for k in range(feasible - 1, 0, -1):
        plan = plan_gender(eligible, k)
        if plan is not None:
            return plan, k
    return None, 0
