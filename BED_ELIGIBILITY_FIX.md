# Bed eligibility fix on main

## Root cause

The Sheets room importer explicitly used Capacity as the default for blank and
invalid Bed cells. app.load_rooms repeated that fallback for NULL Bed, including
in its SQL availability filter. Manual Sheets validation and availability/
highlighting summaries had the same assumption. Missing Cleaning was also
imported as checked. The only_ready_rooms setting could bypass both checkbox
checks entirely.

The checked-in Supabase schema declares Bed INT NOT NULL with no default; it does
not define a Capacity-based database default. The application importer was
writing inferred positive integers into Bed. Existing occupied-room validation
could also retain an old positive Bed if a later zero/blank value reduced the
usable count below current occupancy.

## Changes

- app.py: remove all Bed-to-Capacity fallbacks from loading and availability
  summaries. Always require positive Bed, Cleaning=true and Lock Put=true.
  load_rooms is shared by single, group, bulk and manual room assignment.
- sheets_sync.py: import blank/NULL/invalid/nonpositive Bed as 0 and missing
  Cleaning as false. Preserve edit watermark ordering. Correct previously
  inferred positive Bed values to 0 even if another room-field error prevents
  the remainder of the room update. Allow Bed=0 on an occupied room without
  deleting, moving, or reducing its existing allocation member cells.
- sheets_sync.py: manual transfer validation always enforces readiness, and
  NULL/invalid Bed never falls back to Capacity. The non-DR full pull also checks
  readiness and effective capacity before importing allocation cells; if any
  destination fails, retain the current allocation snapshot instead of deleting
  source assignments for an incomplete/invalid transfer.
- scripts/disaster_recovery.gs: emergency manual validation always requires a
  ready room and a positive integral usable-bed count, even if the old optional
  readiness setting is false.

Priority 1 remains Bed >= Capacity. Priority 2 remains 0 < Bed < Capacity.
Effective capacity remains max(0, min(Capacity, Bed, 5)). The allocator, hostel
fill order, gender separation, request recovery, authentication, notification
system, migrations and hosting/connection configuration are unchanged. The
legacy only_ready_rooms flag no longer bypasses mandatory safety checks.

No production data or existing allocations were modified. Correcting an already
inferred database Bed requires the normal approved Sheets room refresh after
rollout; no migration or database update was executed during this task. Previously
allotted occupants remain in place even if their room becomes ineligible.

## Verification and release

Reviewed main source/diff and performed static Python/Apps Script syntax and
whitespace checks only. No automated tests or live requests were run. Runtime
verification remains: refresh rooms from Sheets, then manually check blank,
whitespace, NULL, 0, invalid and negative Bed values; unchecked/missing checkboxes;
positive Bed below/equal/above Capacity; and occupied-room deactivation. Check
single/group/bulk/manual flows and the displayed availability totals.

No AWS changes were merged or copied. The user subsequently authorized committing
and pushing this fix to main. No manual deployment or database operation is part
of this change; Render may deploy automatically from the push.
