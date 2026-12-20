"""Apply pending SQL migrations in filename order. Idempotent via schema_migrations table."""
import asyncio, pathlib, sys
import asyncpg, os

MIGRATIONS = pathlib.Path(__file__).parent.parent / "migrations"


async def main():
    dsn = os.environ.get("CRM_DB_URL")
    if not dsn:
        raise SystemExit(
            "CRM_DB_URL is required. Copy .env.example to .env and set it. "
            "No database password is shipped in source."
        )
    conn = await asyncpg.connect(dsn)
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now())"
    )
    applied = {r["name"] for r in await conn.fetch("SELECT name FROM schema_migrations")}
    for f in sorted(MIGRATIONS.glob("*.sql")):
        if f.name in applied:
            print(f"skip  {f.name}")
            continue
        async with conn.transaction():
            await conn.execute(f.read_text(encoding="utf-8"))
            await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", f.name)
        print(f"applied {f.name}")
    await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
