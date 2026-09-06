import os
import math
import pandas as pd

# Folder containing the chunk files
folder = r"C:\Users\chetan.shetty\OneDrive - Chambers and Partners\Desktop\files\address_filler\data\chunks"

def combine_chunks(start_num, end_num, output_name):
    dfs = []

    for i in range(start_num, end_num + 1):
        file_path = os.path.join(folder, f"chunk_{i}.xlsx")

        if os.path.exists(file_path):
            print(f"Reading {file_path}")
            dfs.append(pd.read_excel(file_path))
        else:
            print(f"Missing: {file_path}")

    if dfs:
        combined = pd.concat(dfs, ignore_index=True)
        output_path = os.path.join(folder, output_name)
        combined.to_excel(output_path, index=False)
        print(f"Saved: {output_path} ({len(combined):,} rows)")
        return combined

    return pd.DataFrame()


# -------------------------------------------------------
# Create combined files
# -------------------------------------------------------

combine_chunks(11, 13, "combined_chunk_11_13.xlsx")
combine_chunks(14, 18, "combined_chunk_14_18.xlsx")
combine_chunks(19, 20, "combined_chunk_19_20.xlsx")

# -------------------------------------------------------
# Combine chunk_21 to chunk_88
# -------------------------------------------------------

all_dfs = []

for i in range(21, 89):
    file_path = os.path.join(folder, f"chunk_{i}.xlsx")

    if os.path.exists(file_path):
        all_dfs.append(pd.read_excel(file_path))
    else:
        print(f"Missing: {file_path}")

combined_21_88 = pd.concat(all_dfs, ignore_index=True)

total_rows = len(combined_21_88)
part_size = math.ceil(total_rows / 3)

for part in range(3):
    start_row = part * part_size
    end_row = min((part + 1) * part_size, total_rows)

    part_df = combined_21_88.iloc[start_row:end_row]

    output_file = os.path.join(
        folder,
        f"combined_chunk_21_88_part{part + 1}.xlsx"
    )

    part_df.to_excel(output_file, index=False)

    print(
        f"Saved {output_file} "
        f"with {len(part_df):,} rows"
    )

# -------------------------------------------------------
# Create row_test.xlsx from chunk_1
# -------------------------------------------------------

chunk1_path = os.path.join(folder, "chunk_1.xlsx")

df_chunk1 = pd.read_excel(chunk1_path)
row_test = df_chunk1.head(6)

row_test_path = os.path.join(folder, "row_test.xlsx")
row_test.to_excel(row_test_path, index=False)

print(f"Saved: {row_test_path}")