from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext


ROOT = Path(__file__).resolve().parents[2]
_MIGRATION_PATH = ROOT / 'migrations' / 'alembic' / 'versions' / '0122_custom_drop_squad_features.py'
_SPEC = importlib.util.spec_from_file_location('custom_squad_drop_migration', _MIGRATION_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MIGRATION = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MIGRATION)


def test_migration_restores_legacy_squads_and_queues_panel_reconciliation() -> None:
    engine = sa.create_engine('sqlite:///:memory:')
    metadata = sa.MetaData()
    tariffs = sa.Table(
        'tariffs',
        metadata,
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('limit_disabled_squads', sa.JSON),
        sa.Column('expire_free_squads', sa.JSON),
        sa.Column('expire_free_days', sa.Integer),
    )
    subscriptions = sa.Table(
        'subscriptions',
        metadata,
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('tariff_id', sa.Integer),
        sa.Column('connected_squads', sa.JSON),
        sa.Column('status', sa.String),
        sa.Column('end_date', sa.DateTime(timezone=True)),
        sa.Column('traffic_limit_disabled_squads', sa.JSON),
        sa.Column('traffic_limit_panel_bytes', sa.BigInteger),
        sa.Column('expire_disabled_squads', sa.JSON),
        sa.Column('expire_free_until', sa.DateTime(timezone=True)),
        sa.Column('traffic_limit_gb', sa.Integer),
        sa.Column('traffic_used_gb', sa.Float),
        sa.Column('grace_candidate_reason', sa.String),
        sa.Column('grace_candidate_at', sa.DateTime(timezone=True)),
    )
    metadata.create_all(engine)

    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            tariffs.insert(),
            [
                {'id': 1, 'limit_disabled_squads': [], 'expire_free_squads': [], 'expire_free_days': 0},
                {'id': 2, 'limit_disabled_squads': [], 'expire_free_squads': ['free-B'], 'expire_free_days': 3},
                {'id': 3, 'limit_disabled_squads': ['metered-C'], 'expire_free_squads': [], 'expire_free_days': 0},
                {'id': 4, 'limit_disabled_squads': [], 'expire_free_squads': [], 'expire_free_days': 0},
                {'id': 5, 'limit_disabled_squads': [], 'expire_free_squads': ['free-empty'], 'expire_free_days': 3},
                {'id': 6, 'limit_disabled_squads': [], 'expire_free_squads': ['unapplied-free'], 'expire_free_days': 0},
            ],
        )
        conn.execute(
            subscriptions.insert(),
            [
                {
                    'id': 11,
                    'tariff_id': 1,
                    'connected_squads': [],
                    'status': 'active',
                    'end_date': now - timedelta(days=1),
                    'traffic_limit_disabled_squads': [],
                    'traffic_limit_panel_bytes': None,
                    'expire_disabled_squads': ['paid-A'],
                    'expire_free_until': None,
                    'traffic_limit_gb': 100,
                    'traffic_used_gb': 2,
                },
                {
                    'id': 12,
                    'tariff_id': 2,
                    'connected_squads': ['free-B'],
                    'status': 'active',
                    'end_date': now - timedelta(days=1),
                    'traffic_limit_disabled_squads': [],
                    'traffic_limit_panel_bytes': None,
                    'expire_disabled_squads': ['paid-B'],
                    'expire_free_until': now + timedelta(days=1),
                    'traffic_limit_gb': 100,
                    'traffic_used_gb': 2,
                },
                {
                    'id': 13,
                    'tariff_id': 3,
                    'connected_squads': ['unmetered-C'],
                    'status': 'active',
                    'end_date': now + timedelta(days=5),
                    'traffic_limit_disabled_squads': ['metered-C'],
                    'traffic_limit_panel_bytes': 0,
                    'expire_disabled_squads': [],
                    'expire_free_until': None,
                    'traffic_limit_gb': 100,
                    'traffic_used_gb': 120,
                },
                {
                    'id': 15,
                    'tariff_id': 5,
                    'connected_squads': ['free-empty'],
                    'status': 'active',
                    'end_date': now - timedelta(days=1),
                    'traffic_limit_disabled_squads': [],
                    'traffic_limit_panel_bytes': None,
                    'expire_disabled_squads': [],
                    'expire_free_until': now + timedelta(days=1),
                    'traffic_limit_gb': 100,
                    'traffic_used_gb': 2,
                },
                {
                    # Older restore paths could clear their markers before a panel
                    # PATCH failed. Tariff configuration still identifies this row
                    # for a canonical retry.
                    'id': 16,
                    'tariff_id': 6,
                    'connected_squads': ['paid-D'],
                    'status': 'expired',
                    'end_date': now - timedelta(days=1),
                    'traffic_limit_disabled_squads': [],
                    'traffic_limit_panel_bytes': None,
                    'expire_disabled_squads': [],
                    'expire_free_until': None,
                    'traffic_limit_gb': 100,
                    'traffic_used_gb': 2,
                },
                {
                    'id': 14,
                    'tariff_id': 3,
                    'connected_squads': ['metered-C', 'unmetered-C'],
                    'status': 'active',
                    'end_date': now + timedelta(days=5),
                    'traffic_limit_disabled_squads': [],
                    'traffic_limit_panel_bytes': None,
                    'expire_disabled_squads': [],
                    'expire_free_until': None,
                    'traffic_limit_gb': 100,
                    'traffic_used_gb': 100,
                },
            ],
        )

        context = MigrationContext.configure(conn)
        with Operations.context(context):
            _MIGRATION.upgrade()

        migrated_metadata = sa.MetaData()
        migrated_subscriptions = sa.Table('subscriptions', migrated_metadata, autoload_with=conn)
        migrated_queue = sa.Table('subscription_squad_restore_queue', migrated_metadata, autoload_with=conn)
        restored = {
            row.id: row
            for row in conn.execute(
                sa.select(
                    migrated_subscriptions.c.id,
                    migrated_subscriptions.c.connected_squads,
                    migrated_subscriptions.c.status,
                    migrated_subscriptions.c.grace_candidate_reason,
                )
            )
        }
        assert restored[11].connected_squads == ['paid-A']
        assert restored[11].status == 'expired'
        assert restored[11].grace_candidate_reason == 'expired'
        assert restored[12].connected_squads == ['paid-B']
        assert restored[12].status == 'expired'
        assert restored[12].grace_candidate_reason == 'expired'
        assert restored[13].connected_squads == ['unmetered-C', 'metered-C']
        assert restored[13].status == 'limited'
        assert restored[13].grace_candidate_reason == 'limited'
        assert restored[14].status == 'limited'
        assert restored[14].grace_candidate_reason == 'limited'
        assert restored[15].connected_squads == []
        assert restored[15].status == 'expired'
        assert restored[16].connected_squads == ['paid-D']
        assert restored[16].status == 'expired'
        assert conn.execute(
            sa.select(migrated_queue.c.subscription_id).order_by(migrated_queue.c.subscription_id)
        ).scalars().all() == [11, 12, 13, 14, 15]
        assert not {
            'traffic_limit_disabled_squads',
            'traffic_limit_panel_bytes',
            'expire_disabled_squads',
            'expire_free_until',
        } & {column['name'] for column in sa.inspect(conn).get_columns('subscriptions')}
        assert not {
            'limit_disabled_squads',
            'expire_free_squads',
            'expire_free_days',
        } & {column['name'] for column in sa.inspect(conn).get_columns('tariffs')}

        with Operations.context(MigrationContext.configure(conn)):
            _MIGRATION.downgrade()
        assert conn.execute(sa.select(sa.func.count()).select_from(migrated_queue)).scalar_one() == 5
        assert {
            'traffic_limit_disabled_squads',
            'traffic_limit_panel_bytes',
            'expire_disabled_squads',
            'expire_free_until',
        } <= {column['name'] for column in sa.inspect(conn).get_columns('subscriptions')}

    engine.dispose()
