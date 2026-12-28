"""Pure domain logic for snapshot deltas, IGN matching, and rank-up eligibility."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import re

from src.database import MemberOverride, RankRule
from src.scraper import Member

DEFAULT_CLAN_TAGS: tuple[str, ...] = ("req", "requiem", "rqm")

_LEADING_BRACKET_TAG_RE = re.compile(
    r"^\s*(?:\[[^\[\]]{1,20}\]|\([^\(\)]{1,20}\)|\{[^\{\}]{1,20}\}|<[^<>]{1,20}>)\s*"
)
_TRAILING_BRACKET_TAG_RE = re.compile(
    r"\s*(?:\[[^\[\]]{1,20}\]|\([^\(\)]{1,20}\)|\{[^\{\}]{1,20}\}|<[^<>]{1,20}>)\s*$"
)
_RELAXED_STRIP_RE = re.compile(r"[\s_.\-]+")


@dataclass(frozen=True)
class DiscordUserRecord:
    """Discord-agnostic representation of a guild member for IGN matching."""

    discord_id: int
    username: str
    display_name: str
    global_name: str | None = None


@dataclass(frozen=True)
class MemberDelta:
    """Deposit and rank comparison for a single clan member between two snapshots."""

    ign: str
    rank: int
    previous_rank: int | None
    days: int
    start_deposited: int | None
    end_deposited: int
    delta_deposited: int
    is_new: bool
    rank_changed: bool
    discord_id: int | None = None


@dataclass(frozen=True)
class SnapshotDeltaReport:
    """Aggregated result of comparing a start snapshot against an end snapshot."""

    entries: list[MemberDelta]
    left_members: list[Member]
    ignored_igns: list[str]
    total_delta_deposited: int


@dataclass(frozen=True)
class MemberMatch:
    """Match status between a clan member's IGN and a Discord user."""

    member: Member
    discord_id: int | None
    matched_via: str | None  # "override" | "normalized" | "relaxed" | None
    discord_display_name: str | None = None
    ignored: bool = False


@dataclass(frozen=True)
class SyncSummary:
    """Full result of matching a clan roster against Discord guild members."""

    matched: list[MemberMatch]
    unmatched_clan_members: list[Member]
    ignored_members: list[Member]
    unmatched_discord_users: list[DiscordUserRecord]


@dataclass(frozen=True)
class RankUpCandidate:
    """A clan member who satisfies the requirements for their next rank."""

    member: Member
    current_rank: int
    target_rank: int
    required_days: int
    required_deposited: int
    days_surplus: int
    deposited_surplus: int
    discord_id: int | None = None


@dataclass(frozen=True)
class RankUpProgress:
    """Detailed progress evaluation for a member toward their next configured rank."""

    member: Member
    target_rank: int | None
    eligible: bool
    missing_days: int
    missing_deposited: int


def _override_index(
    overrides: Iterable[MemberOverride],
) -> dict[str, MemberOverride]:
    return {override.ign.strip().casefold(): override for override in overrides}


def normalize_ign(
    name: str,
    *,
    clan_tags: Sequence[str] = DEFAULT_CLAN_TAGS,
) -> str:
    """Normalize an IGN or Discord nickname for matching.

    Lowercases text and strips common clan tag decorations such as:
    - Bracketed prefixes/suffixes: ``[REQ] Player``, ``Player (Requiem)``, ``{RQM} Player``
    - Delimited clan prefixes/suffixes: ``REQ.Player``, ``REQ_Player``, ``Player | REQ``

    Preserves meaningful punctuation inside IGNs (such as ``tokyo.`` or ``Alex.K``).
    """
    text = " ".join(name.strip().split())
    if not text:
        return ""

    # Repeatedly strip leading/trailing bracketed tags if non-empty text remains.
    changed = True
    while changed:
        changed = False
        candidate = _LEADING_BRACKET_TAG_RE.sub("", text).strip()
        if candidate and candidate != text:
            text = candidate
            changed = True

        candidate = _TRAILING_BRACKET_TAG_RE.sub("", text).strip()
        if candidate and candidate != text:
            text = candidate
            changed = True

    cleaned_tags = [re.escape(tag.strip()) for tag in clan_tags if tag.strip()]
    if cleaned_tags:
        tags_pattern = "|".join(cleaned_tags)
        prefix_re = re.compile(
            rf"^(?:{tags_pattern})(?:\s*[.\-_|:\/]\s*|\s+)",
            re.IGNORECASE,
        )
        suffix_re = re.compile(
            rf"(?:\s*[|\-:/]\s*|\s+)(?:{tags_pattern})$",
            re.IGNORECASE,
        )

        candidate = prefix_re.sub("", text).strip()
        if candidate:
            text = candidate

        candidate = suffix_re.sub("", text).strip()
        if candidate:
            text = candidate

    # Strip stray leading/trailing separator characters left after tag removal.
    trimmed = text.strip(" |-:/")
    if trimmed:
        text = trimmed

    return " ".join(text.split()).casefold()


def _relaxed_key(normalized: str) -> str:
    return _RELAXED_STRIP_RE.sub("", normalized)


def calculate_snapshot_delta(
    start_members: Sequence[Member],
    end_members: Sequence[Member],
    overrides: Iterable[MemberOverride] = (),
) -> SnapshotDeltaReport:
    """Compare two snapshots and compute deposit deltas per member.

    - Members present in `end_members` but missing from `start_members` are
      marked ``is_new=True`` with ``start_deposited=None`` and
      ``delta_deposited=member.total_deposited``.
    - Members flagged ``ignored_in_reports=True`` in `overrides` are skipped
      and recorded in ``ignored_igns``.
    - Members present in `start_members` but absent from `end_members` (and
      not ignored) are returned in ``left_members``.
    """
    overrides_by_key = _override_index(overrides)

    start_by_key: dict[str, Member] = {
        member.ign.strip().casefold(): member for member in start_members
    }
    end_by_key: dict[str, Member] = {
        member.ign.strip().casefold(): member for member in end_members
    }

    entries: list[MemberDelta] = []
    ignored_igns: list[str] = []
    seen_ignored: set[str] = set()

    for key, end_member in end_by_key.items():
        override = overrides_by_key.get(key)
        if override is not None and override.ignored_in_reports:
            ignored_igns.append(end_member.ign)
            seen_ignored.add(key)
            continue

        start_member = start_by_key.get(key)
        discord_id = override.discord_id if override is not None else None

        if start_member is None:
            entries.append(
                MemberDelta(
                    ign=end_member.ign,
                    rank=end_member.rank,
                    previous_rank=None,
                    days=end_member.days,
                    start_deposited=None,
                    end_deposited=end_member.total_deposited,
                    delta_deposited=end_member.total_deposited,
                    is_new=True,
                    rank_changed=False,
                    discord_id=discord_id,
                )
            )
        else:
            delta = end_member.total_deposited - start_member.total_deposited
            entries.append(
                MemberDelta(
                    ign=end_member.ign,
                    rank=end_member.rank,
                    previous_rank=start_member.rank,
                    days=end_member.days,
                    start_deposited=start_member.total_deposited,
                    end_deposited=end_member.total_deposited,
                    delta_deposited=delta,
                    is_new=False,
                    rank_changed=end_member.rank != start_member.rank,
                    discord_id=discord_id,
                )
            )

    left_members: list[Member] = []
    for key, start_member in start_by_key.items():
        if key in end_by_key:
            continue
        override = overrides_by_key.get(key)
        if override is not None and override.ignored_in_reports:
            if key not in seen_ignored:
                ignored_igns.append(start_member.ign)
                seen_ignored.add(key)
            continue
        left_members.append(start_member)

    entries.sort(
        key=lambda item: (-item.delta_deposited, -item.end_deposited, item.ign.casefold())
    )
    left_members.sort(key=lambda member: (-member.rank, member.ign.casefold()))
    ignored_igns.sort(key=str.casefold)

    total_delta = sum(entry.delta_deposited for entry in entries)
    return SnapshotDeltaReport(
        entries=entries,
        left_members=left_members,
        ignored_igns=ignored_igns,
        total_delta_deposited=total_delta,
    )


def match_members_to_discord(
    clan_members: Sequence[Member],
    discord_users: Sequence[DiscordUserRecord],
    overrides: Iterable[MemberOverride] = (),
    *,
    clan_tags: Sequence[str] = DEFAULT_CLAN_TAGS,
) -> SyncSummary:
    """Match clan roster IGNs to Discord users.

    Resolution order for each non-ignored clan member:
    1. Explicit `member_overrides` mapping (`discord_id`).
    2. Exact normalized match against Discord display name, global name, or username.
    3. Unambiguous relaxed match (ignoring spaces, underscores, dots, and hyphens).
    """
    overrides_by_key = _override_index(overrides)
    discord_by_id: dict[int, DiscordUserRecord] = {
        user.discord_id: user for user in discord_users
    }

    exact_index: dict[str, list[DiscordUserRecord]] = {}
    relaxed_index: dict[str, list[DiscordUserRecord]] = {}

    for user in discord_users:
        candidate_names = [user.display_name, user.username]
        if user.global_name:
            candidate_names.append(user.global_name)

        seen_exact: set[str] = set()
        seen_relaxed: set[str] = set()
        for raw_name in candidate_names:
            norm = normalize_ign(raw_name, clan_tags=clan_tags)
            if norm and norm not in seen_exact:
                seen_exact.add(norm)
                exact_index.setdefault(norm, []).append(user)

            relaxed = _relaxed_key(norm)
            if relaxed and relaxed not in seen_relaxed:
                seen_relaxed.add(relaxed)
                relaxed_index.setdefault(relaxed, []).append(user)

    matched: list[MemberMatch] = []
    unmatched_clan_members: list[Member] = []
    ignored_members: list[Member] = []
    matched_discord_ids: set[int] = set()

    for member in clan_members:
        key = member.ign.strip().casefold()
        override = overrides_by_key.get(key)
        if override is not None and override.ignored_in_reports:
            ignored_members.append(member)
            continue

        # 1. Explicit override takes precedence
        if override is not None and override.discord_id is not None:
            discord_user = discord_by_id.get(override.discord_id)
            matched_discord_ids.add(override.discord_id)
            matched.append(
                MemberMatch(
                    member=member,
                    discord_id=override.discord_id,
                    matched_via="override",
                    discord_display_name=(
                        discord_user.display_name if discord_user is not None else None
                    ),
                )
            )
            continue

        norm_ign = normalize_ign(member.ign, clan_tags=clan_tags)

        # 2. Exact normalized match
        exact_candidates = exact_index.get(norm_ign, [])
        if len(exact_candidates) == 1:
            user = exact_candidates[0]
            matched_discord_ids.add(user.discord_id)
            matched.append(
                MemberMatch(
                    member=member,
                    discord_id=user.discord_id,
                    matched_via="normalized",
                    discord_display_name=user.display_name,
                )
            )
            continue

        # 3. Unambiguous relaxed fallback
        relaxed_ign = _relaxed_key(norm_ign)
        relaxed_candidates = relaxed_index.get(relaxed_ign, [])
        if len(relaxed_candidates) == 1:
            user = relaxed_candidates[0]
            matched_discord_ids.add(user.discord_id)
            matched.append(
                MemberMatch(
                    member=member,
                    discord_id=user.discord_id,
                    matched_via="relaxed",
                    discord_display_name=user.display_name,
                )
            )
            continue

        unmatched_clan_members.append(member)

    unmatched_discord_users = [
        user for user in discord_users if user.discord_id not in matched_discord_ids
    ]

    return SyncSummary(
        matched=matched,
        unmatched_clan_members=unmatched_clan_members,
        ignored_members=ignored_members,
        unmatched_discord_users=unmatched_discord_users,
    )


def evaluate_member_rankup(
    member: Member,
    rank_rules: Iterable[RankRule],
) -> RankUpProgress:
    """Evaluate a single member's progress toward their next configured rank."""
    rules_by_target = {rule.target_rank: rule for rule in rank_rules}
    next_rank = member.rank + 1
    rule = rules_by_target.get(next_rank)
    if rule is None:
        return RankUpProgress(
            member=member,
            target_rank=None,
            eligible=False,
            missing_days=0,
            missing_deposited=0,
        )

    missing_days = max(0, rule.min_days - member.days)
    missing_deposited = max(0, rule.min_deposited - member.total_deposited)
    return RankUpProgress(
        member=member,
        target_rank=next_rank,
        eligible=(missing_days == 0 and missing_deposited == 0),
        missing_days=missing_days,
        missing_deposited=missing_deposited,
    )


def find_eligible_rankups(
    members: Sequence[Member],
    rank_rules: Iterable[RankRule],
    overrides: Iterable[MemberOverride] = (),
    *,
    include_ignored: bool = False,
) -> list[RankUpCandidate]:
    """Return all clan members eligible for promotion to `member.rank + 1`."""
    rules_by_target = {rule.target_rank: rule for rule in rank_rules}
    overrides_by_key = _override_index(overrides)

    candidates: list[RankUpCandidate] = []
    for member in members:
        key = member.ign.strip().casefold()
        override = overrides_by_key.get(key)
        if not include_ignored and override is not None and override.ignored_in_reports:
            continue

        next_rank = member.rank + 1
        rule = rules_by_target.get(next_rank)
        if rule is None:
            continue

        if member.days >= rule.min_days and member.total_deposited >= rule.min_deposited:
            candidates.append(
                RankUpCandidate(
                    member=member,
                    current_rank=member.rank,
                    target_rank=next_rank,
                    required_days=rule.min_days,
                    required_deposited=rule.min_deposited,
                    days_surplus=member.days - rule.min_days,
                    deposited_surplus=member.total_deposited - rule.min_deposited,
                    discord_id=override.discord_id if override is not None else None,
                )
            )

    candidates.sort(
        key=lambda item: (
            -item.target_rank,
            -item.member.days,
            -item.member.total_deposited,
            item.member.ign.casefold(),
        )
    )
    return candidates
