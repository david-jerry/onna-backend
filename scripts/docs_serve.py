import http.server
import socketserver
import webbrowser
import sys
from pathlib import Path

# --- UI & Branding ---
SUCCESS = "\x1b[1;32m [SUCCESS]: "
INFO = "\x1b[1;36m [INFO]: "
ERROR = "\x1b[1;31m [ERROR]: "
TERMINATOR = "\x1b[0m"

# The port to serve the documentation on
PORT = 8008

def main() -> None:
    """
    Starts a local web server to serve the built HTML documentation.

    Workflow:
    1. Locates the 'docs/build/html' directory.
    2. Starts a server on http://localhost:8008.
    3. Automatically opens the system's default web browser.
    """
    build_dir = Path("docs/build/html")
    index_file = build_dir / "index.html"

    if not index_file.exists():
        print(f"{ERROR}Documentation not found at {build_dir}.{TERMINATOR}")
        print(f"{INFO}Please run 'uv run docs-build' first.{TERMINATOR}")
        sys.exit(1)

    # Change directory to the build folder so we serve from the correct root
    import os
    os.chdir(build_dir)

    handler = http.server.SimpleHTTPRequestHandler

    # allow_reuse_address is critical for frequent restarts
    socketserver.TCPServer.allow_reuse_address = True

    try:
        with socketserver.TCPServer(("", PORT), handler) as httpd:
            url = f"http://localhost:{PORT}"
            print(f"{SUCCESS}Documentation server started!{TERMINATOR}")
            print(f"{INFO}Serving at: {url}{TERMINATOR}")
            print(f"{INFO}Press CTRL+C to stop the server.{TERMINATOR}")

            # Automatically open the browser
            webbrowser.open(url)

            httpd.serve_forever()
    except KeyboardInterrupt:
        print(f"\n{INFO}Server stopped by user.{TERMINATOR}")
        sys.exit(0)
    except Exception as e:
        print(f"{ERROR}Could not start server: {e}{TERMINATOR}")
        sys.exit(1)

if __name__ == "__main__":
    main()
