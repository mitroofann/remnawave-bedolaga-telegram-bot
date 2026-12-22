"""Remove fork-only traffic-limit and expiry squad feature columns safely.

Before dropping the feature markers, this revision restores archived squads to
``subscriptions.connected_squads`` and queues a Remnawave sync for each affected
subscription. The application drains that durable queue after startup; panel
outages therefore cannot lose the recovery work.

Revision ID: 0122_custom_drop_squad_features
Revises: 0121
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from alembic import op


revision = '0122_custom_drop_squad_features'
down_revision = '0121'
branch_labels = None
depends_on = None

_SUBSCRIPTION_COLUMNS = (
    'traffic_limit_disabled_squads',
    'traffic_limit_panel_bytes',
    'expire_disabled_squads',
    'expire_free_until',
)
_TARIFF_COLUMNS = ('limit_disabled_squads', 'expire_free_squads', 'expire_free_days')
_QUEUE_TABLE = 'subscription_squad_restore_queue'


def _columns(conn, table: str) -> set[str]:
    inspector = sa.inspect(conn)
    if table not in inspector.get_table_names():
        return set()
    return {column['name'] for column in inspector.get_columns(table)}


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return [value] if value.strip() else []
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if item]


def _queue_and_restore_rows(conn, sub_columns: set[str], tariff_columns: set[str]) -> None:
    marker_columns = [name for name in _SUBSCRIPTION_COLUMNS if name in sub_columns]
    legacy_tariff_columns = [name for name in _TARIFF_COLUMNS if name in tariff_columns]
    if not marker_columns and not legacy_tariff_columns:
        return

    metadata = sa.MetaData()
    subscriptions = sa.Table('subscriptions', metadata, autoload_with=conn)
    queue = sa.Table(_QUEUE_TABLE, metadata, autoload_with=conn)
    tariffs = (
        sa.Table('tariffs', metadata, autoload_with=conn)
        if 'tariffs' in sa.inspect(conn).get_table_names()
        else None
    )

    selected_names = ['id', 'connected_squads', 'status', 'end_date']
    selected_names.extend(marker_columns)
    selected_names.extend(
        name for name in ('traffic_limit_gb', 'traffic_used_gb') if name in sub_columns
    )
    selected = sa.select(*(subscriptions.c[name] for name in selected_names))

    legacy_tariff_columns = [name for name in _TARIFF_COLUMNS if name in tariff_columns]
    if tariffs is not None and legacy_tariff_columns and 'tariff_id' in sub_columns:
        selected = selected.add_columns(*(tariffs.c[name] for name in legacy_tariff_columns)).select_from(
            subscriptions.outerjoin(tariffs, subscriptions.c.tariff_id == tariffs.c.id)
        )

    now = datetime.now(UTC)
    for row in conn.execute(selected).mappings():
        traffic_disabled = _as_list(row.get('traffic_limit_disabled_squads'))
        expire_disabled = _as_list(row.get('expire_disabled_squads'))
        free_until = row.get('expire_free_until')
        panel_override = row.get('traffic_limit_panel_bytes')
        tariff_free_squads = _as_list(row.get('expire_free_squads'))
        tariff_limit_squads = _as_list(row.get('limit_disabled_squads'))
        has_markers = bool(traffic_disabled or expire_disabled or free_until is not None or panel_override is not None)
        end_date = row.get('end_date')
        if end_date is not None and end_date.tzinfo is None:
            end_date = end_date.replace(tzinfo=UTC)
        expired = end_date is not None and end_date <= now
        traffic_limit = row.get('traffic_limit_gb') or 0
        traffic_used = row.get('traffic_used_gb') or 0.0
        try:
            traffic_exhausted = float(traffic_limit) > 0 and float(traffic_used) >= float(traffic_limit)
        except (TypeError, ValueError):
            traffic_exhausted = False
        # Older feature restore paths could commit canonical DB fields, clear their
        # markers, then fail to PATCH the panel. Limit extra reconciliation to rows
        # whose tariff configuration and current billing state prove the feature
        # could have changed their panel state.
        try:
            free_window_days = int(row.get('expire_free_days') or 0)
        except (TypeError, ValueError):
            free_window_days = 0
        # Queue all subscriptions whose former tariff feature could have made a
        # non-durable panel-only change. Marker columns may already have been
        # cleared by an older restore path that committed DB state before a failed
        # panel PATCH.
        legacy_expiry_effect = bool(tariff_free_squads) and free_window_days > 0
        legacy_traffic_effect = traffic_exhausted and bool(tariff_limit_squads)
        if not has_markers and not (legacy_expiry_effect or legacy_traffic_effect):
            continue

        connected = _as_list(row.get('connected_squads'))
        if free_until is not None:
            # Branch B replaced the current list with temporary free servers.
            # The archived list is the authoritative paid-server set, including []
            # when the subscription had no paid squads configured.
            connected = list(expire_disabled)
        else:
            for squad in expire_disabled:
                if squad not in connected:
                    connected.append(squad)

        for squad in traffic_disabled:
            if squad not in connected:
                connected.append(squad)

        values: dict[str, Any] = {'connected_squads': connected}
        status = row.get('status')
        if has_markers or legacy_expiry_effect or legacy_traffic_effect:
            if expired and status in ('active', 'trial', 'limited'):
                # All fork markers are removed. Expired users return to normal expiry.
                values['status'] = 'expired'
            elif not expired and status in ('active', 'trial'):
                # The fork intercepted panel LIMITED events and kept the local status
                # ACTIVE. Restore LIMITED only when canonical DB usage is exhausted.
                if traffic_exhausted and (traffic_disabled or panel_override is not None or tariff_limit_squads):
                    values['status'] = 'limited'

        if has_markers or legacy_expiry_effect or legacy_traffic_effect:
            restored_status = values.get('status', status)
            if (
                restored_status in ('expired', 'limited')
                and 'grace_candidate_reason' in sub_columns
                and 'grace_candidate_at' in sub_columns
            ):
                values['grace_candidate_reason'] = restored_status
                values['grace_candidate_at'] = now

        conn.execute(subscriptions.update().where(subscriptions.c.id == row['id']).values(**values))
        already_queued = conn.execute(
            sa.select(queue.c.subscription_id).where(queue.c.subscription_id == row['id'])
        ).first()
        if already_queued is None:
            conn.execute(queue.insert().values(subscription_id=row['id'], created_at=now))


def upgrade() -> None:
    conn = op.get_bind()
    tables = set(sa.inspect(conn).get_table_names())
    if 'subscriptions' not in tables:
        return

    if _QUEUE_TABLE not in tables:
        op.create_table(
            _QUEUE_TABLE,
            sa.Column(
                'subscription_id',
                sa.Integer(),
                sa.ForeignKey('subscriptions.id', ondelete='CASCADE'),
                primary_key=True,
            ),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )

    _queue_and_restore_rows(conn, _columns(conn, 'subscriptions'), _columns(conn, 'tariffs'))

    for column in _SUBSCRIPTION_COLUMNS:
        if column in _columns(conn, 'subscriptions'):
            op.drop_column('subscriptions', column)
    for column in _TARIFF_COLUMNS:
        if column in _columns(conn, 'tariffs'):
            op.drop_column('tariffs', column)


def downgrade() -> None:
    # Feature data was deliberately migrated back into connected_squads; only
    # empty marker columns can be reconstructed. This does not reactivate the
    # removed feature.
    conn = op.get_bind()
    tables = set(sa.inspect(conn).get_table_names())
    if 'subscriptions' not in tables:
        return

    sub_columns = _columns(conn, 'subscriptions')
    if 'traffic_limit_disabled_squads' not in sub_columns:
        op.add_column(
            'subscriptions',
            sa.Column('traffic_limit_disabled_squads', sa.JSON(), nullable=True, server_default='[]'),
        )
    if 'traffic_limit_panel_bytes' not in sub_columns:
        op.add_column('subscriptions', sa.Column('traffic_limit_panel_bytes', sa.BigInteger(), nullable=True))
    if 'expire_disabled_squads' not in sub_columns:
        op.add_column(
            'subscriptions',
            sa.Column('expire_disabled_squads', sa.JSON(), nullable=True, server_default='[]'),
        )
    if 'expire_free_until' not in sub_columns:
        op.add_column('subscriptions', sa.Column('expire_free_until', sa.DateTime(timezone=True), nullable=True))

    tariff_columns = _columns(conn, 'tariffs')
    if 'tariffs' in sa.inspect(conn).get_table_names():
        if 'limit_disabled_squads' not in tariff_columns:
            op.add_column('tariffs', sa.Column('limit_disabled_squads', sa.JSON(), nullable=True, server_default='[]'))
        if 'expire_free_squads' not in tariff_columns:
            op.add_column('tariffs', sa.Column('expire_free_squads', sa.JSON(), nullable=True, server_default='[]'))
        if 'expire_free_days' not in tariff_columns:
            op.add_column(
                'tariffs',
                sa.Column('expire_free_days', sa.Integer(), nullable=False, server_default='0'),
            )

    # Keep the queue table and all rows intact on downgrade so durable panel
    # recovery work is not discarded; older application versions ignore it.
