import os
import subprocess
import sys
from pathlib import Path

# --- UI & Branding ---
SUCCESS = "\x1b[1;32m [SUCCESS]: "
INFO = "\x1b[1;36m [INFO]: "
ERROR = "\x1b[1;31m [ERROR]: "
TERMINATOR = "\x1b[0m"

def patch_conf_py(docs_path: Path):
    """
    Patches the generated conf.py to include project root in sys.path
    and adds essential FastAPI/Pydantic extensions.
    """
    conf_path = docs_path / "source" / "conf.py"
    if not conf_path.exists():
        print(f"{ERROR}Could not find {conf_path} to patch.{TERMINATOR}")
        return

    print(f"{INFO}Patching conf.py for FastAPI/UV compatibility...{TERMINATOR}")

    extra_config = [
        "\n# -- Custom Path & Extension Setup --\n",
        "import os\n",
        "import sys\n",
        "sys.path.insert(0, os.path.abspath('../../'))\n",
        "\n",
        "extensions = [\n",
        "    'sphinx.ext.autodoc',     # Core library for generating docs from docstrings\n",
        "    'sphinx.ext.napoleon',    # Support for Google/NumPy style docstrings\n",
        "    'sphinx.ext.viewcode',    # Add links to source code in docs\n",
        "    'sphinx.ext.todo',        # Support for todo items\n",
        "]\n",
        "\n",
        "html_theme = 'alabaster'      # Default theme\n"
    ]

    with open(conf_path, "a") as f:
        f.writelines(extra_config)

def main() -> None:
    """
    Initializes Sphinx and automatically configures it.
    Can be run as a standalone script or a post-generation hook.
    """
    docs_path = Path("docs")

    if docs_path.exists():
        print(f"{INFO}Documentation directory already exists. Skipping init.{TERMINATOR}")
        return

    cc_name = "Onna LGA Backend API"
    cc_author = "Jeremiah David"

    # We use 'uv run' if available, otherwise fallback to direct 'sphinx-quickstart'
    base_cmd = ["uv", "run"] if shutil.which("uv") else []

    cmd = base_cmd + [
        "sphinx-quickstart",
        "docs",
        "--sep",
        "-p", cc_name,
        "-a", cc_author,
        "-v", "0.1.0",
        "-l", "en",
        "--quiet"
    ]

    try:
        subprocess.run(cmd, check=True)
        patch_conf_py(docs_path)
        print(f"{SUCCESS}Sphinx initialized and patched successfully!{TERMINATOR}")
    except subprocess.CalledProcessError as e:
        print(f"{ERROR}Failed to initialize Sphinx. Ensure sphinx is installed.{TERMINATOR}")
        sys.exit(1)

if __name__ == "__main__":
    import shutil # Needed for the check in main
    main()
