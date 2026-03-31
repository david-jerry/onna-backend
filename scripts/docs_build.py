import subprocess
import shutil
import sys
from pathlib import Path

# --- UI & Branding ---
SUCCESS = "\x1b[1;32m [SUCCESS]: "
INFO = "\x1b[1;36m [INFO]: "
ERROR = "\x1b[1;31m [ERROR]: "
TERMINATOR = "\x1b[0m"

def main() -> None:
    """
    Initializes the Sphinx documentation directory structure.

    Uses 'sphinx-quickstart' to create the source files and configuration.
    It targets the 'docs/' directory and sets up a source/build separation.
    """
    docs_path = Path("docs")

    if docs_path.exists():
        print(f"{INFO}Documentation directory already exists at {docs_path}.{TERMINATOR}")
        return

    print(f"{INFO}Initializing Sphinx documentation...{TERMINATOR}")

    # Define the quickstart command
    # -q: Quiet mode
    # -p: Project name
    # -a: Author
    # --sep: Separate source and build directories
    cmd = [
        "uv", "run", "sphinx-quickstart",
        "docs",
        "--sep",
        "-p", "Onna LGA Backend API",
        "-a", "Jeremiah David",
        "-v", "0.1.0",
        "-l", "en",
        "--quiet"
    ]

    try:
        subprocess.run(cmd, check=True)
        print(f"{SUCCESS}Sphinx structure created in /docs!{TERMINATOR}")
    except subprocess.CalledProcessError as e:
        print(f"{ERROR}Failed to initialize Sphinx: {e}{TERMINATOR}")
        sys.exit(1)

if __name__ == "__main__":
    main()
