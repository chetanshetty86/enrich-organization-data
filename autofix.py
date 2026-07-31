"""Module to load pre-commit errors and fix Python files using Azure OpenAI."""

import logging
import re
from collections import defaultdict
from pathlib import Path

from openai import AzureOpenAI

client = AzureOpenAI(
    api_key="d5f2ebffc3274129a6c5cb9a5651603f",
    azure_endpoint="https://oai-openai-eastus-shared.services.ai.azure.com",
    azure_deployment="gpt-4o-mini",
    api_version="2024-05-01-preview",
)

DEPLOYMENT = "gpt-4o-mini"

logging.basicConfig(level=logging.INFO)


def load_errors() -> defaultdict[str, list[str]]:
    """Read pre-commit output and group errors by file."""
    errors_by_file: defaultdict[str, list[str]] = defaultdict(list)

    path = Path("errors.txt")
    with path.open(encoding="utf-16") as f:
        text = f.read()

    for line in text.splitlines():
        m = re.match(r"^([^\s:]+\.py):(\d+):", line)

        if m:
            file_path = m.group(1)
            errors_by_file[file_path].append(line)

    return errors_by_file


def fix_file(file_path: str, errors: list[str]) -> None:
    """Fix a Python file based on the provided errors."""
    path = Path(file_path)

    if not path.exists():
        return

    source = path.read_text(encoding="utf-8")

    prompt = f"""
You are fixing Python code.

Requirements:
- Fix ONLY the errors listed below.
- Preserve existing functionality.
- Add docstrings where required.
- Add type hints where required.
- Fix Ruff violations.
- Fix MyPy violations.
- Use pathlib instead of os.path where required.
- Replace print() with logging when needed.
- Do not invent configuration values.
- Return ONLY the updated Python file.
- Do not use markdown.
- Do not use ```python.
- Do not use ```.

The first character of your response must be valid Python code.
Return ONLY raw Python source code.

ERRORS:

{chr(10).join(errors)}

FILE CONTENT:

{source}
"""

    response = client.chat.completions.create(
        model=DEPLOYMENT,
        messages=[
            {
                "role": "system",
                "content": (
                    "You are a senior Python engineer. Return only valid Python code."
                ),
            },
            {
                "role": "user",
                "content": prompt,
            },
        ],
        temperature=0,
    )

    updated_code = response.choices[0].message.content.strip()

    if "```" in updated_code:
        raise ValueError(f"GPT returned markdown for {file_path}")

    path.write_text(updated_code, encoding="utf-8")

    logging.info(f"Updated {file_path}")


def main() -> None:
    """Load errors and fix files accordingly."""
    errors = load_errors()

    for file_path, file_errors in errors.items():
        logging.info(f"Fixing {file_path}")
        fix_file(file_path, file_errors)


if __name__ == "__main__":
    main()
