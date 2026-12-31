import os

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from psycopg import sql


class Command(BaseCommand):
    help = "Create or update Grafana's login, which can read only the public_data views."

    def handle(self, **options):
        password = os.environ.get("GRAFANA_DB_PASSWORD")
        if not password:
            raise CommandError("GRAFANA_DB_PASSWORD is not set")
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = 'grafana'")
            verb = "ALTER" if cursor.fetchone() else "CREATE"
            cursor.execute(
                sql.SQL(verb + " ROLE grafana LOGIN PASSWORD {}").format(sql.Literal(password))
            )
            # Limits a heavy query from an anonymous dashboard visitor.
            cursor.execute("ALTER ROLE grafana SET statement_timeout = '30s'")
            cursor.execute("ALTER ROLE grafana SET default_transaction_read_only = on")
            # Compiling the daily views takes far longer than running them.
            cursor.execute("ALTER ROLE grafana SET jit = off")
            cursor.execute("GRANT USAGE ON SCHEMA public_data TO grafana")
            cursor.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public_data TO grafana")
