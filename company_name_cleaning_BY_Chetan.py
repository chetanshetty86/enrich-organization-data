
import pandas as pd
from cleanco import basename, countrysources, matches
if __name__ == "__main__":
    

    # Input and output files
    input_file = r"C:\Users\chetan.shetty\OneDrive - Chambers and Partners\Desktop\Org_Data_Enrichment\Stage-5_nomatim\output_chunk2_nomatim.xlsx"     # replace with your file name
    output_file = "Chunk_2_updated.xlsx"

    # Load country classification sources once
    classification_sources = countrysources()

    # Read Excel
    df = pd.read_excel(input_file)
    print(df.columns)

    def clean_company(name):

        if pd.isna(name):
            return ""
        return basename(str(name))

    def get_countries(name):
        if pd.isna(name):
            return ""
        return ", ".join(matches(str(name), classification_sources))

    # Clean company name
    df["original_company_name"] = df["company_name"].apply(clean_company)
    # Country matches
    df["country_matches"] = df["original_company_name"].apply(get_countries)
    df.to_excel("test_result.xlsx", index=False)
    print("Saved test_result.xlsx")