import sqlite3

db_path = r"output_chunk_11_13_domain_url_selected_addr.progress.sqlite"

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

# import pandas as pd
# # Files
# main_file = r"C:\Users\chetan.shetty\OneDrive - Chambers and Partners\Desktop\files\address_filler\data\Final_Output_Chunks\chunk_1_enriched_updated.xlsx"
# official_file = r"C:\Users\chetan.shetty\OneDrive - Chambers and Partners\Desktop\test.xlsx"

# output_file = r"C:\Users\chetan.shetty\OneDrive - Chambers and Partners\Desktop\files\address_filler\data\Final_Output_Chunks\chunk_1_enriched_updated1.xlsx"

# # Read Excel files
# main_df = pd.read_excel(main_file)
# official_df = pd.read_excel(official_file)

# # Ensure unique_id has the same dtype in both files
# main_df["unique_id"] = main_df["unique_id"].astype(str)
# official_df["unique_id"] = official_df["unique_id"].astype(str)

# # Create mapping from unique_id -> official_website
# official_map = (
#     official_df[["unique_id", "official_website"]]
#     .dropna(subset=["official_website"])
#     .drop_duplicates(subset=["unique_id"], keep="last")
#     .set_index("unique_id")["official_website"]
# )

# # Update company_url only where official_website exists
# main_df["company_url"] = main_df["unique_id"].map(official_map).fillna(
#     main_df["company_url"]
# )

# # Save result
# main_df.to_excel(output_file, index=False)

# print(f"Updated file saved to:\n{output_file}")
