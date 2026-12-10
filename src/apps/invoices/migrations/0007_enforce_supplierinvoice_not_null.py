from django.db import migrations


def _enforce_pg_not_null(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cur:
        cur.execute(
            "UPDATE invoices_supplierinvoice SET rejection_reason = '' WHERE rejection_reason IS NULL;"
        )
        cur.execute(
            "UPDATE invoices_supplierinvoice SET correction_request_notes = '' WHERE correction_request_notes IS NULL;"
        )
        cur.execute(
            """
            ALTER TABLE invoices_supplierinvoice
                ALTER COLUMN rejection_reason SET DEFAULT '',
                ALTER COLUMN rejection_reason SET NOT NULL,
                ALTER COLUMN correction_request_notes SET DEFAULT '',
                ALTER COLUMN correction_request_notes SET NOT NULL;
            """
        )


def _relax_pg_not_null(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cur:
        cur.execute(
            """
            ALTER TABLE invoices_supplierinvoice
                ALTER COLUMN rejection_reason DROP NOT NULL,
                ALTER COLUMN correction_request_notes DROP NOT NULL;
            """
        )


class Migration(migrations.Migration):
    dependencies = [
        ("invoices", "0006_supplierinvoice_approved_at_and_more"),
    ]

    operations = [
        migrations.RunPython(_enforce_pg_not_null, reverse_code=_relax_pg_not_null),
    ]
