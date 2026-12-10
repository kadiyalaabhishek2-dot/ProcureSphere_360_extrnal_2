from django.db import migrations, models


def _create_pg_audit_trigger(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cur:
        cur.execute(
            """
            CREATE OR REPLACE FUNCTION audit_auditlog_immutable_fn()
            RETURNS TRIGGER AS $$
            BEGIN
                -- The only permitted UPDATE is the referential SET_NULL action on
                -- actor (accounts.User deletion): actor goes non-null -> null and
                -- every other column is unchanged.
                IF TG_OP = 'UPDATE'
                   AND OLD.actor_id IS NOT NULL
                   AND NEW.actor_id IS NULL
                   AND NEW.id IS NOT DISTINCT FROM OLD.id
                   AND NEW.timestamp IS NOT DISTINCT FROM OLD.timestamp
                   AND NEW.action IS NOT DISTINCT FROM OLD.action
                   AND NEW.target_model IS NOT DISTINCT FROM OLD.target_model
                   AND NEW.target_object_id IS NOT DISTINCT FROM OLD.target_object_id
                   AND NEW.previous_state IS NOT DISTINCT FROM OLD.previous_state
                   AND NEW.new_state IS NOT DISTINCT FROM OLD.new_state
                   AND NEW.ip_address IS NOT DISTINCT FROM OLD.ip_address
                   AND NEW.request_id IS NOT DISTINCT FROM OLD.request_id
                   AND NEW.user_agent IS NOT DISTINCT FROM OLD.user_agent THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'AuditLog records are append-only and immutable (% prohibited).', TG_OP;
            END;
            $$ LANGUAGE plpgsql;

            DROP TRIGGER IF EXISTS audit_auditlog_immutable_trg ON audit_auditlog;
            CREATE TRIGGER audit_auditlog_immutable_trg
            BEFORE UPDATE OR DELETE ON audit_auditlog
            FOR EACH ROW
            EXECUTE FUNCTION audit_auditlog_immutable_fn();
            """
        )


def _drop_pg_audit_trigger(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cur:
        cur.execute(
            """
            DROP TRIGGER IF EXISTS audit_auditlog_immutable_trg ON audit_auditlog;
            DROP FUNCTION IF EXISTS audit_auditlog_immutable_fn();
            """
        )


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0003_alter_auditlog_action"),
    ]

    operations = [
        migrations.AlterField(
            model_name="auditlog",
            name="request_id",
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.RunPython(_create_pg_audit_trigger, reverse_code=_drop_pg_audit_trigger),
    ]
