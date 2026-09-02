import sqlite3

db_path = r"chunk_1.progress.sqlite"

conn = sqlite3.connect(db_path)
cur = conn.cursor()

# List all tables
cur.execute("""
    SELECT name
    FROM sqlite_master
    WHERE type='table'
""")

tables = cur.fetchall()

print("Tables found:")
for (table_name,) in tables:
    print(f"\nTable: {table_name}")

    try:
        cur.execute(f"SELECT COUNT(*) FROM [{table_name}]")
        count = cur.fetchone()[0]
        print(f"Rows: {count}")
    except Exception as e:
        print(f"Could not count rows: {e}")

conn.close()