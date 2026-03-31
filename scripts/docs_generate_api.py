import subprocess
import sys
from pathlib import Path

# --- UI & Branding ---
SUCCESS = "\x1b[1;32m [SUCCESS]: "
INFO = "\x1b[1;36m [INFO]: "
ERROR = "\x1b[1;31m [ERROR]: "
TERMINATOR = "\x1b[0m"

def main() -> None:
    """
    Automatically generates Sphinx source files from the FastAPI application code.

    This script:
    1. Targets the 'app/' directory.
    2. Uses 'sphinx-apidoc' to generate .rst files in 'docs/source/api'.
    3. Excludes migrations and tests to keep the documentation clean.
    """
    output_dir = Path("docs/source/api")
    module_dir = Path("app")

    # Ensure the output directory exists
    output_dir.mkdir(parents=True, exist_ok=True)

    print(f"{INFO}Generating API documentation from {module_dir}...{TERMINATOR}")

    # sphinx-apidoc flags:
    # -o: Output directory
    # -f: Force overwrite existing files
    # -e: Put documentation for each module on its own page
    # --separate: Put documentation for each package on its own page
    cmd = [
        "uv", "run", "sphinx-apidoc",
        "-o", str(output_dir),
        str(module_dir),
        "app/migrations/*",  # Exclude DB migrations
        "**/tests/*",        # Exclude tests
        "-f",
        "-e"
    ]

    try:
        subprocess.run(cmd, check=True)
        print(f"{SUCCESS}API reference files generated in {output_dir}!{TERMINATOR}")
        print(f"{INFO}Now run 'uv run docs-build' to compile the HTML.{TERMINATOR}")
    except subprocess.CalledProcessError as e:
        print(f"{ERROR}Failed to generate API docs: {e}{TERMINATOR}")
        sys.exit(1)

if __name__ == "__main__":
    main()
